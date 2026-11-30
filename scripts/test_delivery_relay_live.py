"""Live relay test: sealed note parcels published through a running vicd
delivery journal, scanned independently by two wallets, persisted across a
node restart. Delivery is off-chain — no funds or mining required.

Run from the repo root with the freshly built node binary present:
    python scripts/test_delivery_relay_live.py
"""
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "vicecity"))
import note_delivery as nd          # noqa: E402
import delivery_mailbox as mailbox  # noqa: E402
from dilithium_py.ml_dsa import ML_DSA_65  # noqa: E402

VICD = ROOT / "node" / "target" / "release" / "vicd.exe"
PORT = 9412
NODE = f"http://127.0.0.1:{PORT}"
SCOPE = nd.EXPERIMENTAL_SCOPE


def make_wallet(tag: bytes):
    vk, sk = ML_DSA_65.key_derive(bytes([tag[0]]) * 32)
    wallet = {"vk_hex": vk.hex(), "sk_hex": sk.hex()}
    nd.ensure_delivery_keys(wallet)
    return nd.DeliveryWallet.from_wallet(wallet)


def api(path, payload=None, raw=None):
    url = NODE + path
    data = None if raw is not None else (None if payload is None
                                         else __import__("json").dumps(payload).encode())
    request = urllib.request.Request(url, data=data if raw is None else raw,
                                     method="POST" if (payload or raw) else "GET",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return __import__("json").loads(response.read())
    except urllib.error.HTTPError as error:
        return {"http_error": error.code, "body": error.read().decode()[:200]}


def build_parcel(sender, recipient, recipient_value, change_value):
    r0, r1 = secrets.token_bytes(32), secrets.token_bytes(32)
    env0, cm0 = nd.seal_note_for_address(recipient.address(SCOPE), SCOPE, 0,
                                         recipient_value, r0)
    env1, cm1 = nd.encrypt_envelope(sender.delivery_pk, SCOPE, 1,
                                    sender.owner(SCOPE), change_value, r1)
    payment = bytearray(232)
    payment[0:32] = SCOPE
    payment[96:128] = cm0
    payment[128:160] = nd.envelope_hash(env0)
    payment[160:192] = cm1
    payment[192:224] = nd.envelope_hash(env1)
    return nd.build_parcel(bytes(payment), (env0, env1)), (env0, env1), (r0, r1)


def start_node(datadir):
    process = subprocess.Popen(
        [str(VICD), "--datadir", str(datadir), "--rpc-port", str(PORT),
         "--p2p-port", str(PORT + 1)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(40):
        try:
            if api("/api/info").get("height") is not None:
                return process
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError("vicd did not come up on port %d" % PORT)


def main():
    assert VICD.is_file(), f"missing {VICD} — build vice-node first"
    datadir = Path(tempfile.mkdtemp(prefix="vc_relay_live_"))
    inbox = Path(tempfile.mkdtemp(prefix="vc_inbox_"))
    alice, bob, carol = (make_wallet(t) for t in (b"A", b"B", b"C"))
    process = None
    try:
        process = start_node(datadir)

        # 1) Alice publishes a sealed parcel for Bob (6 VC) with her change (4).
        parcel, _, (r0, r1) = build_parcel(alice, bob, 6, 4)
        seq = mailbox.publish(NODE, parcel)
        print("publish sequence:", seq)
        assert seq == 1

        # 2) Republishing the same parcel deduplicates (never double-delivers).
        assert mailbox.publish(NODE, parcel) == 1, "dedupe failed"

        # 3) Every wallet polls the SAME feed, then decrypts locally.
        scan_bob = mailbox.scan(NODE, bob, inbox / "bob")
        scan_alice = mailbox.scan(NODE, alice, inbox / "alice")
        scan_carol = mailbox.scan(NODE, carol, inbox / "carol")
        print("bob sees:  ", scan_bob.amounts and list(scan_bob.amounts.values()))
        print("alice sees:", scan_alice.amounts and list(scan_alice.amounts.values()))
        print("carol sees:", scan_carol.amounts, "| invalid:", scan_carol.invalid)
        assert list(scan_bob.amounts.values()) == [6]
        assert list(scan_alice.amounts.values()) == [4]
        assert scan_carol.amounts == {} and scan_carol.invalid == 0

        # A second parcel: Bob pays Carol 2 of his 6, change 4 back to Bob.
        parcel2, _, (q0, q1) = build_parcel(bob, carol, 2, 4)
        assert mailbox.publish(NODE, parcel2) == 2
        scan_carol = mailbox.scan(NODE, carol, inbox / "carol")
        scan_bob = mailbox.scan(NODE, bob, inbox / "bob")
        assert list(scan_carol.amounts.values()) == [2]
        assert sorted(scan_bob.amounts.values()) == [4, 6]

        # 4) Opened openings carry the exact randomness needed to spend later.
        openings = nd.receive_parcel(bob, parcel)
        assert [(o.index, o.value, o.randomness) for o in openings] == [(0, 6, r0)]

        # 5) The journal is node state, not chain state: it survives a restart.
        process.terminate()
        process.wait(timeout=15)
        process = start_node(datadir)
        scan_bob = mailbox.scan(NODE, bob, inbox / "bob2")
        assert sorted(scan_bob.amounts.values()) == [4, 6], "journal lost on restart"

        # 6) Corrupted publications are rejected by the node, not just wallets.
        broken = bytearray(parcel2)
        broken[-1] ^= 0x01
        answer = api("/api/v1/shielded/parcels",
                     payload={"parcel": bytes(broken).hex()})
        print("tampered parcel answer:", answer)
        assert answer.get("http_error") == 400

        print("DELIVERY RELAY: PASS (sealed -> relayed -> found only by owner,"
              " dedupe + persistence + tamper rejection)")
    finally:
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
        shutil.rmtree(datadir, ignore_errors=True)
        shutil.rmtree(inbox, ignore_errors=True)


if __name__ == "__main__":
    main()
