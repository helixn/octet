"""Wallet-side operations for transparent transfers and the existing Tier 2 notes."""
import hashlib
import json
import secrets
from urllib.error import HTTPError

from dilithium_py.ml_dsa import ML_DSA_65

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
        # privacy fix (gate review): the commit field carries the NOTE hash,
        # not the sender's transparent commit — no link between the shield
        # and the sender's wallet identity. The amount is 0 publicly; the
        # real amount lives inside the opening, bound by merkle membership.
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


def private_transfer(url, wallet, recipient_vk_hex, amount):
    """Alice creates a note locked to BOB's key. The chain sees an opaque
    commit — no link between Alice's wallet and Bob's identity.
    Returns the opening payload to send to Bob out-of-band."""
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
    rho = secrets.token_bytes(32)
    r = secrets.token_bytes(32)
    note_commit = hashlib.blake2b(
        b"vice-note" + recipient_vk + amount.to_bytes(8, "little") + rho + r,
        digest_size=32).hexdigest()
    outputs = [
        {"commit": note_commit, "amount": 0, "note_commit": note_commit},
    ]
    if total - amount > 0:
        outputs.append({"commit": owner, "amount": total - amount})
    txid, tx = signed_transaction(url, wallet, inputs, outputs)
    # persist our copy (we know the opening but can't spend it)
    wallet_core.add_note(note_commit, wallet["vk"].hex(), amount,
                         rho.hex(), r.hex(), txid)
    wallet_core.mark_note_spent(note_commit)  # we can't spend it (not our key)
    opening = {
        "protocol": "vice-private-v1",
        "note_commit": note_commit,
        "vk_hex": recipient_vk_hex,
        "amount": amount,
        "rho_hex": rho.hex(),
        "r_hex": r.hex(),
        "funding_txid": txid,
    }
    accepted = http_json(url + "/api/tx", tx, timeout=15)["accepted"]
    return accepted, opening


def import_note(opening: dict) -> str:
    """Bob imports the received opening into his wallet notes.json."""
    required = ["note_commit", "vk_hex", "amount", "rho_hex", "r_hex"]
    for field in required:
        if field not in opening:
            raise ValueError(f"opening missing field: {field}")
    if opening.get("protocol") != "vice-private-v1":
        raise ValueError("wrong protocol version")
    wallet_core.add_note(
        opening["note_commit"], opening["vk_hex"], opening["amount"],
        opening["rho_hex"], opening["r_hex"])
    return opening["note_commit"]
