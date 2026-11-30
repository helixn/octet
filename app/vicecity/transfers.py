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
