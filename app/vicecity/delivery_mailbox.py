"""Address-independent VC parcel relay client. Delivery carries no chain confirmation."""
import json
import os
import tempfile
from dataclasses import dataclass
from hashlib import blake2b
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

if __package__:
    from . import note_delivery
else:
    import note_delivery


FEED = "/api/v1/shielded/parcels"
PAGE_SIZE = 32
MAX_RECORDS = 4096


def endpoint(base_url: str) -> str:
    base_url = base_url.strip().rstrip("/")
    url = urlsplit(base_url)
    if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
            or url.password is not None or url.query or url.fragment):
        raise ValueError("Введите HTTP(S)-адрес ноды доставки.")
    return base_url + FEED


def _json_response(request: Request, limit: int):
    with urlopen(request, timeout=15) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Ответ ноды превышает лимит размера.")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("Некорректный ответ ноды доставки.")
    return value


def _payment(raw: bytes) -> bytes:
    payment, _ = note_delivery.parse_parcel(raw)
    if payment[:32] != note_delivery.EXPERIMENTAL_SCOPE:
        raise ValueError("Посылка относится к другой сети.")
    return payment


def read_parcel(path: Path) -> bytes:
    with path.open("rb") as source:
        raw = source.read(note_delivery.PARCEL_SIZE + 1)
    _payment(raw)
    return raw


def publish(base_url: str, raw: bytes) -> int:
    _payment(raw)
    # The node reads request bodies as text, so parcels travel as hex in JSON.
    request = Request(endpoint(base_url),
                      data=json.dumps({"parcel": raw.hex()}).encode("ascii"),
                      method="POST", headers={"Content-Type": "application/json"})
    seq = _json_response(request, 1024).get("sequence")
    if type(seq) is not int or not 1 <= seq <= MAX_RECORDS:
        raise ValueError("Нода не подтвердила доставку посылки.")
    return seq


def _feed(base_url: str):
    """Fetch the same pages for every wallet, before local trial decryption."""
    url = endpoint(base_url)
    after = 0
    records = []
    while True:
        request = Request(f"{url}?after={after}&limit={PAGE_SIZE}")
        page = _json_response(request, (2 * note_delivery.PARCEL_SIZE + 8) * PAGE_SIZE + 256)
        parcels, cursor, more = page.get("parcels"), page.get("next"), page.get("more")
        if (not isinstance(parcels, list) or len(parcels) > PAGE_SIZE
                or type(cursor) is not int or cursor != after + len(parcels)
                or cursor > MAX_RECORDS or type(more) is not bool
                or (more and (not parcels or cursor == MAX_RECORDS))):
            raise ValueError("Некорректная страница посылок ноды.")
        records.extend(parcels)
        if not more:
            return records
        after = cursor


def _save_received(directory: Path, raw: bytes):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / (blake2b(raw, digest_size=32).hexdigest() + ".vcparcel")
    if path.is_file():
        with path.open("rb") as existing:
            if existing.read(len(raw) + 1) == raw:
                return
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temporary:
        temp_path = Path(temporary.name)
        try:
            temporary.write(raw)
            temporary.flush()
            os.fsync(temporary.fileno())
        finally:
            temporary.close()
            try:
                if temp_path.stat().st_size == len(raw):
                    os.replace(temp_path, path)
            finally:
                temp_path.unlink(missing_ok=True)


@dataclass(frozen=True)
class Scan:
    # Public commitments and locally recovered amounts for display. Keep only
    # authenticated ciphertext on disk so restored wallets can reopen it.
    amounts: dict[bytes, int]
    invalid: int


def scan(base_url: str, wallet_delivery, inbox: Path) -> Scan:
    amounts = {}
    invalid = 0
    for record in _feed(base_url):
        try:
            if not isinstance(record, str) or len(record) != 2 * note_delivery.PARCEL_SIZE:
                raise ValueError("Invalid parcel length")
            raw = bytes.fromhex(record)
            payment = _payment(raw)
            notes = note_delivery.receive_parcel(wallet_delivery, raw)
        except ValueError:
            invalid += 1
            continue
        if notes:
            _save_received(inbox, raw)
        # The public encoding interleaves commitment/hash for each output.
        for index, value, _, _ in notes:
            offset = 96 + 64 * index
            amounts[payment[offset:offset + 32]] = value
    return Scan(amounts, invalid)
