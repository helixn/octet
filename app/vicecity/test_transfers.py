"""Wallet regressions for notes saved before and after confirmation tracking."""
import io
import sys
from pathlib import Path
from urllib.error import HTTPError

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import transfers
import wallet_core


def test_only_confirmed_owned_notes_are_available(tmp_path, monkeypatch):
    monkeypatch.setattr(wallet_core, "WALLET_DIR", tmp_path)
    vk = bytes(32).hex()
    def add(i, **data):
        return {"commit_hex": bytes([i]*32).hex(), "vk_hex": vk, "rho_hex": bytes(32).hex(),
                "amount": i, **data}
    confirmed = add(1, spent=True)  # Old client marked a dropped redemption as spent.
    funding = add(2, funding_txid="fund")
    missing = add(3)
    spending = add(4, spend_txid="spend")
    spent = add(5)
    other = add(6, vk_hex="another wallet")
    wallet_core.save_notes([confirmed, funding, missing, spending, spent, other])
    def get(url, timeout):
        if url.endswith("/api/mempool"):
            return {"txs": ["fund", "spend"]}
        if "nullifier_spent" in url:
            return {"spent": url.endswith(transfers.nullifier(spent))}
        if url.endswith(confirmed["commit_hex"]):
            return {"index": 0, "path": []}
        raise HTTPError(url, 404, "Not Found", {}, io.BytesIO(b'{"error":"note not found"}'))
    monkeypatch.setattr(transfers, "http_json", get)
    assert [(s, n["amount"]) for s, n in transfers.note_inventory("local", vk)] == [
        ("available", 1), ("shielding", 2), ("unconfirmed", 3), ("unshielding", 4)]
    persisted = wallet_core.load_notes()
    assert not persisted[0]["spent"] and persisted[4]["spent"]


def test_note_lookup_failure_is_not_a_missing_note(monkeypatch):
    def fail(url, timeout):
        raise HTTPError(url, 503, "Unavailable", {}, io.BytesIO())
    monkeypatch.setattr(transfers, "http_json", fail)
    with pytest.raises(HTTPError) as exc:
        transfers.note_path("local", bytes(32).hex())
    assert exc.value.code == 503


def test_shield_opening_survives_lost_submission_reply(tmp_path, monkeypatch):
    monkeypatch.setattr(wallet_core, "WALLET_DIR", tmp_path)
    wallet = {"vk": bytes(32)}
    monkeypatch.setattr(transfers, "signed_transaction", lambda *args: ("fund", {}))
    def rpc(url, *args, timeout):
        if "/api/utxos" in url:
            return {"utxos": [{"prev_txid": "source", "out_index": 0, "amount": 10}]}
        assert url.endswith("/api/tx")
        assert wallet_core.load_notes()[0]["funding_txid"] == "fund"
        raise TimeoutError()
    monkeypatch.setattr(transfers, "http_json", rpc)
    with pytest.raises(TimeoutError):
        transfers.transfer("local", wallet, 3)
    note, = wallet_core.load_notes()
    assert note["amount"] == 3 and not note["spent"]
    assert bytes.fromhex(note["rho_hex"]) and bytes.fromhex(note["r_hex"])
