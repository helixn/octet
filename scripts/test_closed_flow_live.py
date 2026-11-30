"""Full closed-transfer cycle on a live chain:
Alice pays Bob to his vcp1 address (opaque note outputs + encrypted parcels)
→ Bob scans the journal, his wallet re-derives the notes → Bob spends one via
the regular reveal flow → nullifier burns, transparent balance pays out.
Wallet files are patched into a temp directory — the user's wallet is not
touched. Run from the repo root:
    python scripts/test_closed_flow_live.py
"""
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
_tmp = Path(tempfile.mkdtemp(prefix="vc_closed_"))
wallet_core.WALLET_DIR = _tmp
wallet_core.WALLET_FILE = _tmp / "wallet.json"

import note_delivery  # noqa: E402
import transfers  # noqa: E402
from dilithium_py.ml_dsa import ML_DSA_65  # noqa: E402
from gpu_miner import MINER_EXE, http_json  # noqa: E402

VICD = ROOT / "node" / "target" / "release" / "vicd.exe"
PORT = 9414
NODE = f"http://127.0.0.1:{PORT}"
datadir = _tmp / "chain"


def runtime_wallet(seed_tag: int) -> dict:
    vk, sk = ML_DSA_65.key_derive(bytes([seed_tag]) * 32)
    wallet = {"vk": vk, "sk": sk, "created": time.time()}
    note_delivery.ensure_delivery_keys(wallet)
    return wallet


def commit_of(wallet) -> str:
    import hashlib
    return hashlib.blake2b(wallet["vk"], digest_size=32).hexdigest()


def wait_until(check, attempts=90, delay=4):
    for _ in range(attempts):
        if check():
            return True
        time.sleep(delay)
    return False


def main():
    assert VICD.is_file() and MINER_EXE.is_file(), "build vicd + cuda miner first"
    alice = runtime_wallet(1)
    bob = runtime_wallet(2)
    carol = runtime_wallet(3)
    node = subprocess.Popen(
        [str(VICD), "--datadir", str(datadir), "--rpc-port", str(PORT),
         "--p2p-port", str(PORT + 1)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    miner = None
    try:
        wait_until(lambda: http_json(NODE + "/api/info", timeout=3)["height"] is not None, 30, 1)
        # The chain only pays the miner, so Alice must earn before she can pay.
        miner = subprocess.Popen(
            [sys.executable, str(ROOT / "app" / "vicecity" / "gpu_miner.py"),
             "--node", NODE, "--commit", commit_of(alice)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert wait_until(lambda: sum(
            u["amount"] for u in http_json(NODE + "/api/utxos?commit="
                                           + commit_of(alice))["utxos"]) >= 12
        ), "no mined funds for Alice"
        print("alice funded")

        # 1) Closed payment: 10 VC to Bob's vcp1 address.
        bob_address = note_delivery.DeliveryWallet.from_runtime(bob).address()
        accepted, info = transfers.closed_send(NODE, alice, bob_address, 10)
        assert accepted, "node rejected closed transaction"
        print(f"closed tx accepted: {info['funding_txid'][:12]}… parts={info['parts']}")

        # 2) Wait for the funding block; parcels arrive with random 3-60 s
        # delays plus padding, so Bob's scan polls until everything lands.
        assert wait_until(lambda: not http_json(NODE + "/api/info")["mempool"]), \
            "funding tx not mined"
        received = []
        deadline = time.time() + 220
        while sum(n["amount"] for n in received) < 10 and time.time() < deadline:
            received += transfers.closed_scan(NODE, bob)
            time.sleep(5)
        total = sum(n["amount"] for n in received)
        feed = http_json(NODE + "/api/v1/shielded/parcels?after=0&limit=32")
        print(f"bob scanned: {len(received)} notes, total {total} VC; "
              f"journal holds {feed['next']} parcels (real + padding)")
        assert len(received) == len(info["parts"]) and total == 10
        assert feed["next"] > len(info["parts"]), "padding parcels missing"
        assert transfers.closed_scan(NODE, bob) == [], "rescan must not duplicate"
        assert transfers.closed_scan(NODE, carol) == [], "stranger found notes"

        # 4) Notes enter the tree and become spendable by Bob only.
        assert wait_until(lambda: sum(
            n["amount"] for s, n in transfers.note_inventory(NODE, bob["vk"].hex())
            if s == "available") == 10), "notes not available in tree"
        inventory = transfers.note_inventory(NODE, bob["vk"].hex())
        note = next(n for s, n in inventory if s == "available")
        assert transfers.reveal(NODE, bob, note)
        nf = transfers.nullifier(note)
        assert wait_until(lambda: http_json(
            NODE + "/api/nullifier_spent?nf=" + nf)["spent"]), "nullifier not burned"
        balance = http_json(NODE + "/api/balance?commit=" + commit_of(bob))["balance"]
        print("bob transparent balance after reveal:", balance, "VC")
        assert balance >= note["amount"]
        print("CLOSED FLOW: PASS (vcp1 payment → encrypted delivery → owner-only "
              "recovery → regular reveal spends it)")
    finally:
        for process in (miner, node):
            if process is not None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
        shutil.rmtree(_tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
