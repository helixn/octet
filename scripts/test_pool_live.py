"""Tier-3 shielded pool: the acceptance scenario on a live chain (M2b).

Run A (fee 1, exact review numbers): alice deposits 13 VC (fee 1 → pool +12),
transfers 10 to bob (change 2). Bob's wallet #1 rebuilt from the same backup
finds exactly 10 by scanning ONLY /api/pool/info + /api/pool/stream (the test
wraps transfers.http_json and asserts no logged GET ever names a note commit
or a vcp1 address). Bob → carol 7 (change 3); bob's wallet #2: the old note
is spent (nullifier seen), only 3 available; carol sees 7; bob exits his 3
(fee 0) → transparent +3, pool 12-7+... = 9 by exact deltas; alice rescans
and finds her own change note 2.

Run B (fee 0, quick, fresh chain): deposit 5 → transfer 5 (zero-value change)
→ full exit 5 → pool total == 0, bob transparent +5.

Run C: stream-replay consistency — PoolTreeLocal rebuilt from the stream
matches GET /api/pool/info root after both runs (full reorg coverage lives
in node/vice-node/tests/reorg.rs; a Python single-node reorg duplicates it).

The default run checks wallet witnesses with the reference relation and uses
a dummy receipt on an isolated dev node. With --real-proofs the wallet uses
its configured local prover and the node verifies each receipt. Both modes
use synthetic wallets in temporary directories.
    python scripts/test_pool_live.py --real-proofs
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "vicecity"))
import wallet_core  # noqa: E402

# Isolate ALL wallet state before anything reads it.
_tmp = Path(tempfile.mkdtemp(prefix="vc_pool_"))

import note_delivery  # noqa: E402
import pool_model  # noqa: E402
import pool_prove  # noqa: E402
from specs.shielded_pool import payment_model as pm  # noqa: E402
import transfers  # noqa: E402
from dilithium_py.ml_dsa import ML_DSA_65  # noqa: E402
from gpu_miner import MINER_EXE, http_json  # noqa: E402

VICD = Path(os.environ.get("VC_TEST_VICD", ROOT / "node" / "target" / "release" / "vicd.exe"))

# --- M2b proof injection -------------------------------------------------------
# Under --dev-pool-no-verify the node decodes ONLY the 284-byte journal and
# never touches the receipt bytes, so "AAAA" (canonical base64, 3 zero bytes)
# rides along untouched. The wrapper keeps the real call contract visible:
# the v2 relation for all three operations, including deposit conservation.
PROVED = []


def fake_prove(payment: bytes, witness: bytes) -> str:
    assert len(payment) == 284 and payment[0] == 2 and payment[1] in (0, 1, 2)
    pm.check_wallet_witness_v2(payment, witness)
    PROVED.append(payment.hex())
    return "AAAA"

# --- client call recorder (privacy assertions) --------------------------------
CALLS = []
_real_http_json = transfers.http_json


def recording_http_json(url, payload=None, **kw):
    if payload is None:
        CALLS.append(url)
    return _real_http_json(url, payload, **kw)


transfers.http_json = recording_http_json

HEX64 = re.compile(r"[0-9a-fA-F]{64}")


def assert_pool_only_calls(since=0):
    """Wallet pool traffic: pool/info + pool/stream only — no commit, no vcp1."""
    for url in CALLS[since:]:
        assert re.match(r"http://127\.0\.0\.1:\d+/api/pool/(info|stream)", url), url
        assert not HEX64.search(url), url
        assert "vcp1" not in url, url


# --- harness helpers ------------------------------------------------------------

def runtime_wallet(seed_tag: int) -> dict:
    vk, sk = ML_DSA_65.key_derive(bytes([seed_tag]) * 32)
    wallet = {"vk": vk, "sk": sk, "created": time.time()}
    note_delivery.ensure_delivery_keys(wallet)
    return wallet


def commit_of(wallet) -> str:
    import hashlib
    return hashlib.blake2b(wallet["vk"], digest_size=32).hexdigest()


def use_wallet_home(tag: str):
    """Point wallet_core storage at a fresh home (wallet.json + notes.json)."""
    home = _tmp / tag
    home.mkdir(parents=True, exist_ok=True)
    wallet_core.WALLET_DIR = home
    wallet_core.WALLET_FILE = home / "wallet.json"


def wait_until(check, attempts=90, delay=3):
    for _ in range(attempts):
        try:
            if check():
                return True
        except OSError:
            pass
        time.sleep(delay)
    return False


def mined(url):
    return wait_until(lambda: http_json(url + "/api/info", timeout=4)["mempool"] == 0)


def pool_total(url):
    return http_json(url + "/api/pool/info", timeout=4)["total"]


def start_stack(port, alice_commit, real_proofs):
    """vicd --dev-pool-no-verify + GPU miner into a fresh datadir; returns procs."""
    datadir = _tmp / f"chain{port}"
    node = subprocess.Popen(
        [str(VICD), "--datadir", str(datadir), "--rpc-port", str(port),
         "--p2p-port", str(port + 1)] + ([] if real_proofs else ["--dev-pool-no-verify"]),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert wait_until(
        lambda: http_json(f"http://127.0.0.1:{port}/api/info", timeout=3)["height"] is not None,
        30, 1), "node did not start"
    miner = subprocess.Popen(
        [sys.executable, str(ROOT / "app" / "vicecity" / "gpu_miner.py"),
         "--node", f"http://127.0.0.1:{port}", "--commit", alice_commit],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return node, miner


def stop(*procs):
    for process in procs:
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


def vcp1_of(wallet, scope):
    return note_delivery.DeliveryWallet.from_runtime(wallet).address(scope)


def stream_root_matches(url, scope):
    """Run C helper: the wallet-side replay of the stream pins the node root."""
    tree = pool_model.PoolTreeLocal(scope)
    for record in transfers.pool_feed(url, -1, 20):
        for note in record["created"]:
            tree.push(bytes.fromhex(note["commit"]))
    return tree.root().hex() == http_json(url + "/api/pool/info", timeout=4)["root"]


def journal_field(payment_hex, start, end):
    return int.from_bytes(bytes.fromhex(payment_hex)[start:end], "little")


# --- Run A: the exact review numbers, fee 1 -------------------------------------

def run_a(real_proofs):
    alice, bob, carol = runtime_wallet(1), runtime_wallet(2), runtime_wallet(3)
    url = "http://127.0.0.1:9420"
    node = miner = None
    try:
        use_wallet_home("aliceA")
        assert commit_of(alice)
        node, miner = start_stack(9420, commit_of(alice), real_proofs)
        assert wait_until(lambda: sum(u["amount"] for u in http_json(
            url + "/api/utxos?commit=" + commit_of(alice))["utxos"]) >= 20), \
            "no mined funds for Alice"
        genesis = transfers.pool_genesis_id(url)
        scope = transfers.pool_scope_of(genesis)
        assert http_json(url + "/api/pool/info")["scope"] == scope.hex()

        # 1) deposit 13 with fee 1 → journal deposit_total 12, pool +12, leaves 2
        accepted, dep = transfers.pool_deposit(url, alice, genesis, 12, 1)
        assert accepted
        assert real_proofs or dep["payment"] == PROVED[-1], "deposit proof missing"
        pay = bytes.fromhex(dep["payment"])
        assert pay[0] == 2 and pay[1] == 2
        assert journal_field(dep["payment"], 268, 276) == 12, "deposit_total must be 12"
        assert journal_field(dep["payment"], 276, 284) == 1, "deposit fee must be 1"
        assert mined(url), "deposit not mined"
        info = http_json(url + "/api/pool/info")
        assert info["total"] == 12 and info["leaves"] == 2 and info["roots"] == 2, info
        found = transfers.pool_scan(url, alice, genesis)
        assert [f["amount"] for f in found] == [12], found  # zero-pad not recorded
        assert transfers.pool_spendable(alice) == {"total": 12, "count": 1, "max": 12}
        print("A1 deposit: pool total 12, alice holds one 12 VC note")

        # 2) alice → bob 10 (change 2), fee 0 — spends the single 12 note
        bob_address = vcp1_of(bob, scope)
        accepted, sinfo = transfers.pool_send(url, alice, genesis, bob_address, 10, 0)
        assert accepted
        assert real_proofs or sinfo["nullifier"] == bytes.fromhex(PROVED[-1])[68:100].hex()
        assert mined(url)
        assert pool_total(url) == 12, "transfer fee 0 must not move the budget"

        # 3) bob wallet #1: fresh backup → scan finds exactly 10, privacy rule
        mark = len(CALLS)
        use_wallet_home("bobA1")
        bob_backup = dict(bob)  # same keys — wallet #2 later re-loads this backup
        found = transfers.pool_scan(url, bob, genesis)
        assert [f["amount"] for f in found] == [10], found
        assert transfers.pool_spendable(bob) == {"total": 10, "count": 1, "max": 10}
        assert_pool_only_calls(mark)
        print("A2 bob#1 scanned 10 VC with pool-only queries (no commit, no vcp1)")

        # 4) bob → carol 7 (change 3), mined; bob wallet #2: 10 spent, 3 left
        carol_address = vcp1_of(carol, scope)
        assert transfers.pool_send(url, bob, genesis, carol_address, 7, 0)[0]
        assert mined(url)
        use_wallet_home("bobA2")
        bob = dict(bob_backup)
        found = transfers.pool_scan(url, bob, genesis)
        assert [f["amount"] for f in found] == [3], found
        assert transfers.pool_spendable(bob) == {"total": 3, "count": 1, "max": 3}
        old = [n for n in wallet_core.load_notes() if n["amount"] == 10]
        assert old and all(n.get("spent") for n in old), "old note must be spent"
        print("A3 bob#2 from backup: 10 VC note spent by nullifier, 3 VC spendable")

        # 5) carol finds her 7
        use_wallet_home("carolA")
        found = transfers.pool_scan(url, carol, genesis)
        assert [f["amount"] for f in found] == [7], found
        assert transfers.pool_spendable(carol)["total"] == 7

        # 6) bob exits his 3 (fee 0): transparent +3; pool 12 - 3 = 9 exactly
        use_wallet_home("bobA2")
        bob_note = max((n for n in wallet_core.load_notes() if n.get("pool")
                        and not n.get("spent")), key=lambda n: n["amount"])
        assert bob_note["amount"] == 3
        assert transfers.pool_exit(url, bob, genesis, bob_note["commit_hex"], 3, 0)[0]
        assert mined(url)
        balance = http_json(url + "/api/balance?commit=" + commit_of(bob))["balance"]
        assert balance == 3, f"bob transparent balance must be 3, got {balance}"
        assert pool_total(url) == 9, f"pool total must be 9, got {pool_total(url)}"
        print("A4 bob exit: transparent 3 VC, pool budget 12-3 = 9 (fee 1 rode the deposit)")

        # 7) alice rescans: her own change note 2, the 12 spent
        use_wallet_home("aliceA")
        transfers.pool_scan(url, alice, genesis)
        assert transfers.pool_spendable(alice) == {"total": 2, "count": 1, "max": 2}
        print("A5 alice scanned own change note 2 VC")

        # 8) stream-replay consistency (run C) — wallet tree pins the node root
        assert stream_root_matches(url, scope), "stream replay must match pool root"
        print("RUN A: PASS")
    finally:
        stop(node, miner)


# --- Run B: fee 0, fresh chain, deposit → transfer → full exit -------------------

def run_b(real_proofs):
    alice, bob = runtime_wallet(4), runtime_wallet(5)
    url = "http://127.0.0.1:9430"
    node = miner = None
    try:
        use_wallet_home("aliceB")
        node, miner = start_stack(9430, commit_of(alice), real_proofs)
        assert wait_until(lambda: sum(u["amount"] for u in http_json(
            url + "/api/utxos?commit=" + commit_of(alice))["utxos"]) >= 5), \
            "no mined funds for Alice (run B)"
        genesis = transfers.pool_genesis_id(url)
        scope = transfers.pool_scope_of(genesis)

        assert transfers.pool_deposit(url, alice, genesis, 5, 0)[0]
        assert mined(url) and pool_total(url) == 5
        assert [f["amount"] for f in transfers.pool_scan(url, alice, genesis)] == [5]
        assert transfers.pool_send(url, alice, genesis, vcp1_of(bob, scope), 5, 0)[0]
        assert mined(url)  # change lands as a real ZERO-value note

        use_wallet_home("bobB")
        found = transfers.pool_scan(url, bob, genesis)
        assert [f["amount"] for f in found] == [5], found
        note = [n for n in wallet_core.load_notes()
                if n.get("pool") and not n.get("spent")][0]
        assert transfers.pool_exit(url, bob, genesis, note["commit_hex"], 5, 0)[0]
        assert mined(url)
        assert pool_total(url) == 0, "after a full exit the pool budget must be 0"
        assert http_json(url + "/api/balance?commit=" + commit_of(bob))["balance"] == 5
        assert stream_root_matches(url, scope)
        print("RUN B: PASS (fee-0 cycle, pool drained to 0)")
    finally:
        stop(node, miner)


def main():
    parser = argparse.ArgumentParser(description="Test shielded deposits, transfers and exits on a local node.")
    parser.add_argument("--real-proofs", action="store_true", help="require a local prover and verify receipts in vicd")
    real_proofs = parser.parse_args().real_proofs
    if real_proofs and not pool_prove.available():
        parser.error(pool_prove.UNAVAILABLE)
    if not real_proofs:
        pool_prove.prove = fake_prove
    assert VICD.is_file() and MINER_EXE.is_file(), "build vicd + cuda miner first"
    try:
        run_a(real_proofs)
        run_b(real_proofs)
        print("RUN C: PASS (stream replay == pool root on both chains; "
              "block reorg coverage lives in vice-node/tests/reorg.rs)")
        print("POOL LIVE: PASS (strict STARK verification)" if real_proofs
              else f"POOL LIVE: PASS (dev dry-run, {len(PROVED)} synthetic receipts)")
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
