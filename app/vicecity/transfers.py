"""Wallet-side operations for transparent transfers and the existing Tier 2 notes."""
import hashlib
import json
import secrets
import threading
import time
from urllib.error import HTTPError

from dilithium_py.ml_dsa import ML_DSA_65

import delivery_mailbox
import note_delivery
import wallet_core
from gpu_miner import http_json


def nullifier(note):
    return hashlib.blake2b(b"vice-nullifier" + bytes.fromhex(note["rho_hex"])
                           + bytes.fromhex(note["commit_hex"]), digest_size=32).hexdigest()


def note_path(url, commit):
    try:
        return http_json(url + "/api/note_path?commit=" + commit, timeout=5)
    except HTTPError as error:
        if error.code == 404 and json.loads(error.read()).get("error") == "note not found":
            return None
        raise


def note_inventory(url, vk_hex):
    notes = [n for n in wallet_core.load_notes() if n["vk_hex"] == vk_hex]
    pool = set(http_json(url + "/api/mempool", timeout=4)["txs"]) if notes else set()
    inventory = []
    for note in notes:
        spent = http_json(url + "/api/nullifier_spent?nf=" + nullifier(note), timeout=4)["spent"]
        if spent:
            if not note.get("spent"):
                wallet_core.mark_note_spent(note["commit_hex"])
            continue
        if note.get("spend_txid") in pool:
            state = "unshielding"
        elif note_path(url, note["commit_hex"]) is not None:
            state = "available"
            # Older wallets set spent at submission. A dropped transaction
            # leaves its confirmed note spendable on this node.
            if note.get("spent"):
                wallet_core.update_note(note["commit_hex"], spent=False)
        elif note.get("funding_txid") in pool:
            state = "shielding"
        elif note.get("rejected"):
            continue
        else:
            state = "unconfirmed"
        inventory.append((state, note))
    return inventory


def signed_transaction(url, wallet, inputs, outputs):
    built = http_json(url + "/api/tx_unsigned", {"inputs": inputs, "outputs": outputs})
    tx = json.loads(built["tx"])
    sig = ML_DSA_65.sign(wallet["sk"], bytes.fromhex(built["txid"]))
    for entry in tx["inputs"]:
        entry["vk"] = list(wallet["vk"])
        entry["sig"] = list(sig)
    return built["txid"], tx


def transfer(url, wallet, amount, recipient=None):
    """A recipient creates a public transfer. Omitting it shields to this wallet."""
    if amount <= 0:
        raise ValueError("Выберите сумму больше нуля.")
    owner = hashlib.blake2b(wallet["vk"], digest_size=32).hexdigest()
    if recipient is not None:
        if len(recipient) != 64 or any(c not in "0123456789abcdefABCDEF" for c in recipient):
            raise ValueError("Код получателя должен содержать 64 шестнадцатеричных символа.")
        recipient = recipient.lower()
    coins = http_json(url + "/api/utxos?commit=" + owner, timeout=5)["utxos"]
    total = 0
    inputs = []
    for coin in sorted(coins, key=lambda u: u["amount"], reverse=True)[:50]:
        inputs.append({"prev_txid": coin["prev_txid"], "out_index": coin["out_index"]})
        total += coin["amount"]
        if total >= amount:
            break
    if total < amount:
        raise ValueError(f"Для этой операции доступно {total} VC, выбрано {amount} VC.")
    output = {"commit": recipient or owner, "amount": amount}
    if recipient is None:
        rho, salt = secrets.token_bytes(32), secrets.token_bytes(32)
        commit = hashlib.blake2b(b"vice-note" + wallet["vk"] + amount.to_bytes(8, "little")
                                 + rho + salt, digest_size=32).hexdigest()
        # This output carries only the note hash and a zero amount. The public
        # inputs and change still identify the funding and its total value.
        output = {"commit": commit, "amount": 0, "note_commit": commit}
    outputs = [output]
    if total > amount:
        outputs.append({"commit": owner, "amount": total - amount})
    txid, tx = signed_transaction(url, wallet, inputs, outputs)
    if recipient is None:
        # Persist the opening before broadcast: the response can be lost even
        # if the node has already accepted the transaction.
        wallet_core.add_note(commit, wallet["vk"].hex(), amount, rho.hex(), salt.hex(), txid)
    try:
        return http_json(url + "/api/tx", tx, timeout=15)["accepted"]
    except HTTPError as error:
        if error.code == 400 and recipient is None:
            wallet_core.update_note(commit, rejected=True)
        raise


def reveal(url, wallet, note):
    if note["vk_hex"] != wallet["vk"].hex():
        raise ValueError("Нота принадлежит другому кошельку.")
    if note.get("spend_txid") in set(http_json(url + "/api/mempool", timeout=4)["txs"]):
        raise ValueError("Раскрытие этой ноты уже ожидает блока.")
    proof = note_path(url, note["commit_hex"])
    if proof is None:
        raise ValueError("Этой ноты пока нет в блоках подключённой ноды.")
    nf = nullifier(note)
    if http_json(url + "/api/nullifier_spent?nf=" + nf, timeout=4)["spent"]:
        raise ValueError("Эта нота уже раскрыта.")
    owner = hashlib.blake2b(wallet["vk"], digest_size=32).hexdigest()
    inputs = [{"prev_txid": nf, "out_index": 0, "note_spend": {
        "vk": note["vk_hex"], "amount": note["amount"], "rho": note["rho_hex"],
        "r": note["r_hex"], "index": proof["index"], "path": proof["path"]}}]
    txid, tx = signed_transaction(url, wallet, inputs, [{"commit": owner, "amount": note["amount"]}])
    wallet_core.update_note(note["commit_hex"], spend_txid=txid)
    return http_json(url + "/api/tx", tx, timeout=15)["accepted"]


import random as _random


def _random_split(amount: int, min_parts: int = 2, max_parts: int = 5) -> list:
    """Split amount into random parts that sum exactly to amount.
    Breaks the 1:1 link between "total shielded" and "individual notes" —
    observers see N opaque commits, not one note of the full amount."""
    if amount < min_parts:
        return [amount]  # too small to split
    n = _random.randint(min_parts, max_parts)
    if amount < n:
        n = amount
    # generate n-1 cut points, sort, diff = parts
    cuts = sorted(_random.sample(range(1, amount), min(n - 1, amount - 1)))
    parts = [b - a for a, b in zip([0] + cuts, cuts + [amount])]
    return [p for p in parts if p > 0] or [amount]


def private_transfer(url, wallet, recipient_vk_hex, amount):
    """Alice creates a note locked to BOB's key. The chain sees an opaque
    commit — the recipient is hidden behind the hash. Returns the opening
    payload to send to Bob out-of-band.

    HONEST LIMITS (no-zk, crypto.md §4.8):
    - The amount IS visible by subtraction (transparent in − change out)
    - Alice is linked to the note creation (transparent input)
    - The opening reveals everything at spend time
    - Full privacy requires Tier 3 (zk-SNARKs) — roadmap item"""
    if amount <= 0:
        raise ValueError("Выберите сумму больше нуля.")
    recipient_vk = bytes.fromhex(recipient_vk_hex)
    if len(recipient_vk) != 1952:
        raise ValueError("recipient_vk must be 1952 bytes (ML-DSA-65 vk)")
    owner = hashlib.blake2b(wallet["vk"], digest_size=32).hexdigest()
    coins = http_json(url + "/api/utxos?commit=" + owner, timeout=5)["utxos"]
    total = 0
    inputs = []
    for coin in sorted(coins, key=lambda u: u["amount"], reverse=True)[:50]:
        inputs.append({"prev_txid": coin["prev_txid"], "out_index": coin["out_index"]})
        total += coin["amount"]
        if total >= amount:
            break
    if total < amount:
        raise ValueError(f"Доступно {total} VC, нужно {amount} VC.")
    # random split: break the total into unpredictable denominations
    # observers see N opaque commits — cannot determine individual amounts
    parts = _random_split(amount, min_parts=2, max_parts=5)
    outputs = []
    openings = []
    for part in parts:
        rho = secrets.token_bytes(32)
        r = secrets.token_bytes(32)
        note_commit = hashlib.blake2b(
            b"vice-note" + recipient_vk + part.to_bytes(8, "little") + rho + r,
            digest_size=32).hexdigest()
        outputs.append({"commit": note_commit, "amount": 0,
                        "note_commit": note_commit})
        openings.append({
            "note_commit": note_commit,
            "vk_hex": recipient_vk_hex,
            "amount": part,
            "rho_hex": rho.hex(),
            "r_hex": r.hex(),
        })
    if total - amount > 0:
        outputs.append({"commit": owner, "amount": total - amount})
    txid, tx = signed_transaction(url, wallet, inputs, outputs)
    opening = {
        "protocol": "vice-private-v1",
        "funding_txid": txid,
        "notes": openings,
    }
    accepted = http_json(url + "/api/tx", tx, timeout=15)["accepted"]
    return accepted, opening


def _closed_derive_r(rho: bytes) -> bytes:
    """The envelope carries 32 random bytes; a vice-note needs rho+r (64).
    r is derived from rho so one opening secret fits the fixed envelope."""
    return hashlib.blake2b(b"vice-note-r" + rho, digest_size=32).digest()


def _closed_note_commit(recipient_vk: bytes, amount: int, rho: bytes) -> str:
    r = _closed_derive_r(rho)
    return hashlib.blake2b(b"vice-note" + recipient_vk
                           + amount.to_bytes(8, "little") + rho + r,
                           digest_size=32).hexdigest()


def _closed_payment(scope: bytes, commitment: bytes, env0: bytes,
                    decoy_commitment: bytes, env1: bytes) -> bytes:
    payment = bytearray(232)
    payment[0:32] = scope
    payment[96:128] = commitment
    payment[128:160] = note_delivery.envelope_hash(env0)
    payment[160:192] = decoy_commitment
    payment[192:224] = note_delivery.envelope_hash(env1)
    return bytes(payment)


def closed_send(url, wallet, address, amount):
    """Closed transfer to a vcp1 shielded address.

    Chain side: opaque note outputs locked to the recipient's key, split into
    2-5 random denominations (like private_transfer). Delivery side: one
    encrypted parcel per note through the node journal — the recipient and
    the per-note amount are visible to no one but the two wallets. Each
    parcel carries a decoy envelope for the sender so all publications look
    identical. Found notes open into notes.json (closed_scan), then the
    regular Раскрыть operation spends them."""
    if amount <= 0:
        raise ValueError("Выберите сумму больше нуля.")
    scope, recipient_vk, _nk_hash, recipient_ek = \
        note_delivery.decode_shielded_address(
            address, note_delivery.EXPERIMENTAL_SCOPE)
    if not wallet.get("delivery_pk_hex"):
        raise ValueError("В кошельке нет ключа доставки — обновите кошелёк.")
    owner = hashlib.blake2b(wallet["vk"], digest_size=32).hexdigest()
    coins = http_json(url + "/api/utxos?commit=" + owner, timeout=5)["utxos"]
    total = 0
    inputs = []
    for coin in sorted(coins, key=lambda u: u["amount"], reverse=True)[:50]:
        inputs.append({"prev_txid": coin["prev_txid"], "out_index": coin["out_index"]})
        total += coin["amount"]
        if total >= amount:
            break
    if total < amount:
        raise ValueError(f"Доступно {total} VC, нужно {amount} VC.")
    self_delivery = note_delivery.DeliveryWallet.from_runtime(wallet)
    self_owner = self_delivery.owner(scope)
    parts = _random_split(amount, min_parts=2, max_parts=5)
    outputs = []
    parcels = []
    for part in parts:
        rho = secrets.token_bytes(32)
        note_commit = _closed_note_commit(recipient_vk, part, rho)
        outputs.append({"commit": note_commit, "amount": 0,
                        "note_commit": note_commit})
        # The journal slot carries FRESH RANDOM bytes, never the on-chain
        # commit: after decrypting, the recipient recomputes the note commit
        # from his own key + the opening, so no identifier is shared between
        # the parcel journal and the chain. An observer cannot connect a
        # parcel to any transaction at all.
        slot = secrets.token_bytes(32)
        envelope = note_delivery.seal_opaque(recipient_ek, scope, 0,
                                             slot, part, rho)
        decoy_rho = secrets.token_bytes(32)
        decoy_commit = note_delivery.note_commitment(scope, self_owner, 0, decoy_rho)
        decoy = note_delivery.seal_opaque(self_delivery.delivery_pk, scope, 1,
                                          decoy_commit, 0, decoy_rho)
        parcels.append(note_delivery.build_parcel(
            _closed_payment(scope, slot, envelope, decoy_commit, decoy),
            (envelope, decoy)))
    if total - amount > 0:
        outputs.append({"commit": owner, "amount": total - amount})
    txid, tx = signed_transaction(url, wallet, inputs, outputs)
    accepted = http_json(url + "/api/tx", tx, timeout=15)["accepted"]
    # Cover traffic: extra parcels with random openings. Real and padding are
    # byte-indistinguishable, so the parcel count no longer reveals how many
    # notes the payment created.
    for _ in range(_random.randint(1, 3)):
        parcels.append(_junk_parcel(self_delivery, scope))
    _schedule_parcels(url, parcels)
    return accepted, {"protocol": "vice-closed-v1", "funding_txid": txid,
                      "parts": parts, "parcels": len(parcels), "delayed": True}


def _junk_parcel(delivery, scope) -> bytes:
    """Valid-format parcel sealed to ourselves with random slots and zero
    values — decrypts to a no-op for us, to nothing for anyone else."""
    rho = secrets.token_bytes(32)
    envelope = note_delivery.seal_opaque(delivery.delivery_pk, scope, 0,
                                         secrets.token_bytes(32), 0, rho)
    decoy_commit = note_delivery.note_commitment(scope, delivery.owner(scope),
                                                 0, secrets.token_bytes(32))
    decoy = note_delivery.seal_opaque(delivery.delivery_pk, scope, 1,
                                      decoy_commit, 0, secrets.token_bytes(32))
    return note_delivery.build_parcel(
        _closed_payment(scope, secrets.token_bytes(32), envelope,
                        decoy_commit, decoy), (envelope, decoy))


def _schedule_parcels(url, parcels) -> None:
    """Publish in shuffled order after INDEPENDENT random delays (3-60 s
    measured from a common start), so the journal cannot be paired with the
    funding transaction by timing and the last parcel still arrives within a
    minute rather than after N stacked sleeps."""
    def worker():
        start = time.monotonic()
        pending = sorted(parcels, key=lambda _p: _random.uniform(3.0, 60.0))
        deadlines = [_random.uniform(3.0, 60.0) for _ in pending]
        for parcel, delay in zip(pending, deadlines):
            time.sleep(max(0.0, start + delay - time.monotonic()))
            for attempt in range(4):
                try:
                    delivery_mailbox.publish(url, parcel)
                    break
                except (OSError, ValueError):
                    time.sleep(10 * (attempt + 1))
    threading.Thread(target=worker, daemon=True).start()


def closed_scan(url, wallet):
    """Decrypt every parcel on the node with this wallet's delivery key.
    A genuine note re-derives to its own on-chain commitment, is stored like
    import_note, and becomes spendable through the existing Раскрыть flow."""
    if not wallet.get("delivery_sk_hex"):
        raise ValueError("В кошельке нет ключа доставки — обновите кошелёк.")
    delivery = note_delivery.DeliveryWallet.from_runtime(wallet)
    my_vk_hex = wallet["vk"].hex()
    known = {n["commit_hex"] for n in wallet_core.load_notes()}
    found = []
    for record in delivery_mailbox._feed(url):
        if (not isinstance(record, str)
                or len(record) != 2 * note_delivery.PARCEL_SIZE):
            continue
        try:
            openings = note_delivery.receive_opaque_parcel(
                delivery, bytes.fromhex(record))
        except ValueError:
            continue
        for opening in openings:
            if opening.value <= 0:
                continue  # decoy and padding envelopes open to a no-op
            # The journal slot is random noise by design; the real note
            # commit is recomputed from OUR key and the decrypted opening.
            rho = opening.randomness
            commit = _closed_note_commit(wallet["vk"], opening.value, rho)
            if commit in known:
                continue
            # The opening alone proves nothing: anyone can seal an envelope to
            # our delivery key. Accept the note only once its commitment is
            # really in the on-chain note tree; while the funding tx is still
            # unmined a later scan picks the parcel up again from the journal.
            if note_path(url, commit) is None:
                continue
            wallet_core.add_note(commit, my_vk_hex, opening.value,
                                 rho.hex(), _closed_derive_r(rho).hex())
            known.add(commit)
            found.append({"commit_hex": commit, "amount": opening.value})
    return found


def import_note(opening: dict) -> list:
    """Bob imports the received opening(s) into his wallet notes.json.
    Supports both single-note (legacy) and multi-note (random split)."""
    if opening.get("protocol") != "vice-private-v1":
        raise ValueError("wrong protocol version")
    if "notes" in opening:
        # multi-note format (random split)
        for note in opening["notes"]:
            wallet_core.add_note(
                note["note_commit"], note["vk_hex"], note["amount"],
                note["rho_hex"], note["r_hex"])
        return [n["note_commit"] for n in opening["notes"]]
    # legacy single-note format
    wallet_core.add_note(
        opening["note_commit"], opening["vk_hex"], opening["amount"],
        opening["rho_hex"], opening["r_hex"])
    return [opening["note_commit"]]


# ===================== Tier-3 shielded pool (SPEC-v2, M2b) =====================
# Журналы на 284 байта собирает pool_model, ноты шифрует note_delivery (vcp1),
# дерево и аннуляторы кошелёк строит локально по публичному потоку
# GET /api/pool/stream. Приватность соблюдена: ноду кошелёк спрашивает
# только про /api/pool/info и /api/pool/stream — никаких запросов по коммиту
# ноты или адресу vcp1. Доказательство отдаёт pool_prove (внешний генератор
# М0-б); под --dev-pool-no-verify нода читает один журнал платежа и
# игнорирует байты receipt — живой тест подменяет prove фиктивной выдачей.
import base64 as _base64

import pool_model
import pool_prove

# Идентично vice_core::tx::pool_owner_message: подпись владельца пул-ноты
# идёт по доменно-разделённому сообщению, а не по голому txid.
POOL_OWNER_PREFIX = b"pool-owner"


def pool_genesis_id(url) -> str:
    """Идентификатор генисис-блока ноды: BLAKE2b-256 заголовка блока 0
    в канонической сериализации serde_json (порядок полей Rust-структуры)."""
    header = http_json(url + "/api/block/0", timeout=5)["header"]
    ordered = {key: header[key] for key in
               ("version", "height", "prev_hash", "merkle_root", "timestamp",
                "target", "seed_block", "note_root", "nonce", "solution")}
    return hashlib.blake2b(json.dumps(ordered, separators=(",", ":")).encode(),
                           digest_size=32).hexdigest()


def pool_scope_of(genesis_id_hex: str) -> bytes:
    """Область пула этой цепи: digest(b"scope", genesis_id, pool_id)."""
    return pool_model.pool_scope(bytes.fromhex(genesis_id_hex))


def _pool_info(url) -> dict:
    return http_json(url + "/api/pool/info", timeout=5)


def pool_feed(url, after=-1, limit=20) -> list:
    """Записи потока пула после высоты `after`: все страницы (limit <= 20)."""
    records, cursor = [], after
    while True:
        page = http_json(f"{url}/api/pool/stream?after={cursor}"
                         f"&limit={min(limit, 20)}", timeout=8)
        records += page["blocks"]
        if not page.get("more"):
            return records
        cursor = page["next"]


def _pool_context(url, wallet, genesis_id_hex):
    """(область пула, кошелёк доставки) с проверкой сети и ключей кошелька."""
    scope = pool_scope_of(genesis_id_hex)
    if _pool_info(url).get("scope") != scope.hex():
        raise ValueError("Нода относится к другой сети — пул недоступен.")
    if not wallet.get("delivery_sk_hex"):
        raise ValueError("В кошельке нет ключа доставки — обновите кошелёк.")
    return scope, note_delivery.DeliveryWallet.from_runtime(wallet)


def _pool_signed_transaction(url, wallet, inputs, outputs, *, deposit_proof=None):
    """Собирает транзакцию на ноде (txid считает нода) и подписывает входы.

    Прозрачные входы подписывает настоящий ключ владельца UTXO — это его
    деньги, здесь владение и должно быть видно. Proof-вход подписывает
    ЭФЕМЕРНЫЙ ключ: настоящая привязка к ноте живёт внутри доказательства
    (ключевой nullifier + подпись скрытого владельца в witness), а узлу
    нужна только формальная проверка. Своим vk такой вход склеивал бы
    пополнения и траты одного кошелька — аудит Tier-3 это и показал."""
    if deposit_proof is not None:
        payment, receipt = deposit_proof
        # Match the field order of Rust TxOut in Transaction::unsigned_payload.
        # A deposit is signed locally, including its UTXOs and transparent change.
        canonical_out = []
        for output in outputs:
            entry = {"commit": output["commit"], "amount": output["amount"], "note_commit": None}
            if "pool_out" in output:
                entry["pool_out"] = {key: output["pool_out"][key]
                                     for key in ("commit", "envhash", "envelope")}
            canonical_out.append(entry)
        references = [[i["prev_txid"], i["out_index"], None] for i in inputs]
        payload = [1, references, canonical_out, [0, None], payment, receipt]
        txid = hashlib.blake2b(json.dumps(payload, separators=(",", ":")).encode("ascii"),
                               digest_size=32).digest()
        signature = list(ML_DSA_65.sign(wallet["sk"], txid))
        signed = [dict(i, vk=list(wallet["vk"]), sig=signature) for i in inputs]
        return txid.hex(), {"version": 1, "inputs": signed, "outputs": canonical_out,
                            "pool_payment": payment, "pool_receipt": receipt}

    built = http_json(url + "/api/tx_unsigned", {"inputs": inputs, "outputs": outputs})
    tx = json.loads(built["tx"])
    txid = bytes.fromhex(built["txid"])
    ephemeral_vk, ephemeral_sk = ML_DSA_65.key_derive(secrets.token_bytes(32))
    owner_sig = ML_DSA_65.sign(ephemeral_sk, hashlib.blake2b(
        POOL_OWNER_PREFIX + txid, digest_size=32).digest())
    for entry in tx["inputs"]:
        if not entry.get("proof_spend"):
            raise ValueError("Нода вернула неожиданный вход закрытой траты.")
        entry["vk"] = list(ephemeral_vk)
        entry["sig"] = list(owner_sig)
    return built["txid"], tx


def _pool_out(commit: bytes, envelope: bytes) -> dict:
    """Запись pool_out: коммит ноты, хеш оболочки и сам шифротекст (vcp1)."""
    return {"commit": commit.hex(), "amount": 0, "pool_out": {
        "commit": commit.hex(),
        "envhash": note_delivery.envelope_hash(envelope).hex(),
        "envelope": _base64.b64encode(envelope).decode()}}


def _pool_seal(delivery_pk: bytes, scope: bytes, index: int, owner: bytes,
               value: int, rho: bytes) -> tuple[bytes, bytes]:
    """Запечатывает ноту (value, rho) получателю; возвращает (оболочку, коммит)."""
    commit = pool_model.note_commit(owner, value, rho, scope=scope)
    envelope = note_delivery.seal_opaque(delivery_pk, scope, index, commit,
                                         value, rho)
    return envelope, commit


def _pool_broadcast(url, tx) -> str:
    try:
        return http_json(url + "/api/tx", tx, timeout=20)["accepted"]
    except HTTPError as error:
        detail = ""
        if error.code == 400:
            try:
                detail = ": " + str(json.loads(error.read()).get("error"))
            except (ValueError, KeyError):
                pass
        raise ValueError("Нода отклонила пул-транзакцию (HTTP 400)"
                         + detail) from None


def _pool_own_notes(wallet) -> list:
    """Пуловые записи кошелька (включая помеченные потраченными)."""
    my_vk = wallet["vk"].hex()
    return [n for n in wallet_core.load_notes()
            if n.get("pool") and n["vk_hex"] == my_vk]


def _pool_note(wallet, commit_hex: str) -> dict:
    """Своя неизрасходованная пул-нота по коммиту — иначе понятная ошибка."""
    note = next((n for n in _pool_own_notes(wallet)
                 if n["commit_hex"] == commit_hex), None)
    if note is None:
        raise ValueError("Такой ноты нет в кошельке — обновите баланс.")
    if note.get("spent"):
        raise ValueError("Эта нота уже потрачена — обновите баланс.")
    if not note.get("pool_siblings") or not note.get("anchor_hex"):
        raise ValueError("Для ноты нет пути Меркла — обновите баланс.")
    return note


def _pool_nullifier(delivery, note, scope: bytes) -> bytes:
    """Ключевой аннулятор ноты: BLAKE2b(digest(b"spend-tag", scope, commit,
    позиция), ключ nk) — позиция у ноты постоянна на всё время её жизни."""
    return pool_model.keyed_nullifier(
        delivery.nullifier_key, scope, bytes.fromhex(note["commit_hex"]),
        note["pool_position"])


def _pool_witness(payment: bytes, wallet, delivery, note, out_notes, scope: bytes) -> bytes:
    """6569-байтное свидетельство расхода: вход, позиция, путь, выходы, подпись."""
    siblings = tuple(bytes.fromhex(s) for s in note["pool_siblings"])
    if pool_model.root(scope, bytes.fromhex(note["commit_hex"]),
                       note["pool_position"],
                       siblings) != bytes.fromhex(note["anchor_hex"]):
        raise ValueError("Нота устарела после перестройки цепи — обновите баланс.")
    input_note = (pool_model.owner_from_wallet(wallet, scope), note["amount"],
                  bytes.fromhex(note["rho_hex"]))
    return pool_model.build_witness_spend(
        input_note, wallet, note["pool_position"], siblings, out_notes[0],
        out_notes[1] if len(out_notes) > 1 else None, payment)


def _pool_spend(url, wallet, genesis_id_hex, note, kind, out_seals,
                transparent=(), exit_dest=None, exit_amount=0, fee=0):
    """Общий расход пул-ноты (перевод и выход): журнал → witness →
    доказательство → транзакция с одним proof-входом (prev_txid = аннулятор)
    и подписью владельца поверх сообщения pool-owner."""
    scope, delivery = _pool_context(url, wallet, genesis_id_hex)
    sealed = []
    for index, (delivery_pk, owner, value) in enumerate(out_seals):
        rho = secrets.token_bytes(32)
        envelope, commit = _pool_seal(delivery_pk, scope, index, owner, value, rho)
        sealed.append((envelope, commit, owner, value, rho))
    anchor = bytes.fromhex(note["anchor_hex"])
    nullifier = _pool_nullifier(delivery, note, scope)
    out0, envhash0 = sealed[0][1], note_delivery.envelope_hash(sealed[0][0])
    if kind == pool_model.KIND_TRANSFER:
        journal = pool_model.build_payment_v2(
            kind, scope=scope, anchor=anchor, nullifier=nullifier,
            out0=out0, envhash0=envhash0,
            out1=sealed[1][1], envhash1=note_delivery.envelope_hash(sealed[1][0]),
            fee=fee)
        out_notes = tuple((item[2], item[3], item[4]) for item in sealed[:2])
    else:
        journal = pool_model.build_payment_v2(
            kind, scope=scope, anchor=anchor, nullifier=nullifier,
            out0=out0, envhash0=envhash0,
            exit_dest=exit_dest, exit_amount=exit_amount, fee=fee)
        out_notes = ((sealed[0][2], sealed[0][3], sealed[0][4]),)
    receipt = pool_prove.prove(
        journal, _pool_witness(journal, wallet, delivery, note, out_notes, scope))
    inputs = [{"prev_txid": journal[68:100].hex(), "out_index": 0,
               "proof_spend": {"payment": journal.hex(), "receipt": receipt}}]
    outputs = [_pool_out(item[1], item[0]) for item in sealed] + list(transparent)
    txid, tx = _pool_signed_transaction(url, wallet, inputs, outputs)
    return _pool_broadcast(url, tx), {"txid": txid,
                                      "nullifier": journal[68:100].hex()}


def pool_deposit(url, wallet, genesis_id_hex, amount, fee, recipient_wallet=None):
    """Пополнение пула: прозрачные входы → журнал kind=2 + две ноты.

    Первая нота — вся сумма, вторая — нулевая заглушка: журнал и политика
    кошелька требуют оба слота заполненными, а перевод расходует ровно одну
    ноту, поэтому вход обязан быть не меньше суммы перевода. Нода сверяет
    баланс: Σ прозрачных входов == сдача + deposit_total + fee. Владелец нот —
    плательщик (или recipient_wallet, который найдёт их своим pool_scan)."""
    if amount <= 0:
        raise ValueError("Выберите сумму больше нуля.")
    if fee < 0:
        raise ValueError("Комиссия не может быть отрицательной.")
    scope, _delivery = _pool_context(url, wallet, genesis_id_hex)
    recipient = recipient_wallet or wallet
    if recipient is not wallet and not recipient.get("delivery_pk_hex"):
        raise ValueError("У получателя нет ключа доставки — пополнение невозможно.")
    recipient_delivery = note_delivery.DeliveryWallet.from_runtime(recipient)
    owner = pool_model.owner_from_wallet(recipient, scope)
    self_commit = hashlib.blake2b(wallet["vk"], digest_size=32).hexdigest()
    coins = http_json(url + "/api/utxos?commit=" + self_commit, timeout=5)["utxos"]
    total, inputs = 0, []
    for coin in sorted(coins, key=lambda u: u["amount"], reverse=True)[:50]:
        inputs.append({"prev_txid": coin["prev_txid"], "out_index": coin["out_index"]})
        total += coin["amount"]
        if total >= amount + fee:
            break
    if total < amount + fee:
        raise ValueError(f"Доступно {total} VC, нужно {amount + fee} VC.")
    change = total - amount - fee
    parts = [amount, 0]
    notes = [(owner, value, secrets.token_bytes(32)) for value in parts]
    envelopes = [_pool_seal(recipient_delivery.delivery_pk, scope, index, *note)
                 for index, note in enumerate(notes)]
    journal = pool_model.build_payment_v2(
        pool_model.KIND_DEPOSIT, scope=scope,
        out0=envelopes[0][1], envhash0=note_delivery.envelope_hash(envelopes[0][0]),
        out1=envelopes[1][1], envhash1=note_delivery.envelope_hash(envelopes[1][0]),
        deposit_total=amount, fee=fee)
    witness = pool_model.build_witness_deposit(*notes, recipient, journal)
    receipt = pool_prove.prove(journal, witness)
    outputs = [_pool_out(commit, envelope) for envelope, commit in envelopes]
    if change > 0:
        outputs.append({"commit": self_commit, "amount": change})
    txid, tx = _pool_signed_transaction(url, wallet, inputs, outputs,
                                        deposit_proof=(journal.hex(), receipt))
    accepted = _pool_broadcast(url, tx)
    return accepted, {"txid": txid, "payment": journal.hex(),
                      "deposit_total": amount, "fee": fee,
                      "change": change, "parts": parts}


def pool_send(url, wallet, genesis_id_hex, vcp1_address, amount, fee):
    """Перевод внутри пула на адрес vcp1: одна своя нота → получатель + сдача.

    Форма журнала M2-б расходует ровно одну ноту (value ≥ amount + fee);
    если самой крупной ноты не хватает — сообщение «Всего {total} VC,
    крупнейшая нота — {max} VC». Доказательство строится синхронно здесь,
    поэтому вызывающий код (GUI) обязан запускать функцию в фоновом потоке."""
    if amount <= 0:
        raise ValueError("Выберите сумму больше нуля.")
    if fee < 0:
        raise ValueError("Комиссия не может быть отрицательной.")
    scope, _delivery = _pool_context(url, wallet, genesis_id_hex)
    recipient_scope, recipient_vk, recipient_nk_hash, recipient_ek = \
        note_delivery.decode_shielded_address(vcp1_address, scope)
    recipient_owner = note_delivery.owner_id_from_hashes(
        recipient_scope, recipient_vk, recipient_nk_hash,
        note_delivery.delivery_key_hash(recipient_ek))
    summary = pool_spendable(wallet)
    if not summary["count"]:
        raise ValueError("В пуле нет ваших нот — сначала пополните пул "
                         "прозрачной отправкой самому себе.")
    if summary["max"] < amount + fee:
        raise ValueError(f"Всего {summary['total']} VC, крупнейшая нота — "
                         f"{summary['max']} VC")
    note = max((n for n in _pool_own_notes(wallet) if not n.get("spent")
                and n.get("pool_siblings") and n.get("anchor_hex")),
               key=lambda n: n["amount"])
    self_delivery = note_delivery.DeliveryWallet.from_runtime(wallet)
    self_owner = pool_model.owner_from_wallet(wallet, scope)
    return _pool_spend(
        url, wallet, genesis_id_hex, note, pool_model.KIND_TRANSFER,
        out_seals=[(recipient_ek, recipient_owner, amount),
                   (self_delivery.delivery_pk, self_owner,
                    note["amount"] - amount - fee)],
        fee=fee)


def pool_exit(url, wallet, genesis_id_hex, commit_hex, amount, fee):
    """Выход из пула: нота → прозрачный вывод (свой commit, сумма amount).

    Нода требует ровно один прозрачный выход (exit_dest, exit_amount) и
    реальную ноту сдачи в слоте out0 (при полном выходе — нота с нулевой
    суммой)."""
    if amount <= 0:
        raise ValueError("Выберите сумму больше нуля.")
    if fee < 0:
        raise ValueError("Комиссия не может быть отрицательной.")
    scope, _delivery = _pool_context(url, wallet, genesis_id_hex)
    note = _pool_note(wallet, commit_hex)
    if note["amount"] < amount + fee:
        raise ValueError(f"В ноте {note['amount']} VC, нужно {amount + fee} VC.")
    dest = hashlib.blake2b(wallet["vk"], digest_size=32).hexdigest()
    self_delivery = note_delivery.DeliveryWallet.from_runtime(wallet)
    self_owner = pool_model.owner_from_wallet(wallet, scope)
    return _pool_spend(
        url, wallet, genesis_id_hex, note, pool_model.KIND_EXIT,
        out_seals=[(self_delivery.delivery_pk, self_owner,
                    note["amount"] - amount - fee)],
        transparent=[{"commit": dest, "amount": amount}],
        exit_dest=bytes.fromhex(dest), exit_amount=amount, fee=fee)


def pool_spendable(wallet, vk_hex: str | None = None) -> dict:
    """Сводка доступных пул-нот кошелька для GUI: {total, count, max}."""
    vk_hex = vk_hex or wallet["vk"].hex()
    notes = [n for n in wallet_core.load_notes()
             if n.get("pool") and not n.get("spent") and n["vk_hex"] == vk_hex]
    return {"total": sum(n["amount"] for n in notes), "count": len(notes),
            "max": max((n["amount"] for n in notes), default=0)}


def _pool_replay(records, scope: bytes):
    """Локальное дерево по потоку: (дерево, множество аннуляторов,
    {коммит: (позиция, корень блока создания, siblings на конец блока)})."""
    tree = pool_model.PoolTreeLocal(scope)
    spent, seen = set(), {}
    for record in records:
        for note in record["created"]:
            position = tree.push(bytes.fromhex(note["commit"]))
            seen[note["commit"]] = (position, record["pool_root"])
        spent.update(record["spent"])
    for commit in list(seen):
        position, root = seen[commit]
        seen[commit] = (position, root, [s.hex() for s in tree.path_of(position)])
    return tree, spent, seen


def pool_scan(url, wallet, genesis_id_hex) -> list:
    """Тихое сканирование пула по публичному потоку (только stream и info).

    Дерево и аннуляторы строятся заново по всему потоку, поэтому откат цепи
    обрабатывается сам: ноты, чьи коммиты исчезли из истории, удаляются, а
    восстановленные аннуляторы снимают отметку «потрачена». Конверты
    пробуются своим delivery_sk (чужие молча отбрасываются), коммит
    пересчитывается и сверяется с потоком; нулевые заглушки не записываются.
    Возвращает список новых нот [{commit_hex, amount}]."""
    scope, delivery = _pool_context(url, wallet, genesis_id_hex)
    info = _pool_info(url)
    cursor = wallet.get("pool_scan_cursor") or {}
    records = pool_feed(url, -1, 20)
    last = records[-1] if records else None
    if cursor.get("hash"):
        # Перемотка: блок-якорь курсора исчез из потока или изменил хеш —
        # курсор обнуляется, дерево пересобирается с нуля (см. docstring).
        anchor_rec = next((r for r in records
                           if r["height"] == cursor.get("block_height")), None)
        if anchor_rec is None or anchor_rec["block_hash"] != cursor["hash"]:
            cursor = {}
    if cursor and cursor.get("height") == info["height"] \
            and cursor.get("leaves") is not None:
        return []  # цепь с прошлого скана не изменилась
    tree, spent, seen = _pool_replay(records, scope)
    if tree.root().hex() != info["root"]:
        raise ValueError("Дерево пула разошлось с нодой — попробуйте позже.")
    owner = pool_model.owner_from_wallet(wallet, scope)
    my_vk = wallet["vk"].hex()
    # 1) сверка с цепью: пропавшие коммиты удаляются, статусы аннуляторов
    #    пересчитываются (после отката цепи нота может снова стать живой)
    notes = wallet_core.load_notes()
    kept, changed = [], False
    for note in notes:
        if not note.get("pool"):
            kept.append(note)
            continue
        if note["commit_hex"] not in seen:
            changed = True
            continue
        flag = _pool_nullifier(delivery, note, scope).hex() in spent
        if note.get("spent") != flag:
            note["spent"] = flag
            changed = True
        kept.append(note)
    if changed:
        wallet_core.save_notes(kept)
        notes = kept
    own = {n["commit_hex"] for n in notes if n.get("pool")}
    # 2) новые ноты: каждый конверт потока пробуется обоими индексами слота
    found = []
    for record in records:
        for note in record["created"]:
            commit_hex = note["commit"]
            if commit_hex in own:
                continue
            envelope = _base64.b64decode(note["envelope_b64"])
            opened = None
            for index in (0, 1):
                opened = note_delivery.open_opaque(
                    delivery.delivery_sk, scope, index,
                    bytes.fromhex(commit_hex), envelope)
                if opened is not None:
                    break
            if opened is None or opened[0] <= 0:
                continue  # чужой конверт или нулевая заглушка
            value, rho = opened
            if pool_model.note_commit(owner, value, rho,
                                      scope=scope).hex() != commit_hex:
                continue
            position, root, siblings = seen[commit_hex]
            nf = pool_model.keyed_nullifier(delivery.nullifier_key, scope,
                                            bytes.fromhex(commit_hex), position)
            wallet_core.add_note(commit_hex, my_vk, value, rho.hex(), "",
                                 funding_txid=str(record["height"]))
            wallet_core.update_note(commit_hex, pool=True, anchor_hex=root,
                                    pool_position=position, pool_siblings=siblings,
                                    spent=nf.hex() in spent)
            own.add(commit_hex)
            if nf.hex() not in spent:
                found.append({"commit_hex": commit_hex, "amount": value})
    wallet["pool_scan_cursor"] = {
        "height": info["height"], "leaves": tree.count,
        "block_height": last["height"] if last else None,
        "hash": last["block_hash"] if last else None}
    wallet_core.save_wallet(wallet)
    return found
