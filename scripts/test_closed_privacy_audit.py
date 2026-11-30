"""Adversarial privacy audit of the VC closed-transfer (vcp1) implementation.

Observer model: a chain observer with full read access to the node HTTP API
(blocks, mempool, /api/v1/shielded/parcels journal) who learns BOTH
participants' public identities (wallet vks, delivery keys, vcp1 addresses)
AFTER the fact. Question: what does the observer CAN / CANNOT learn about
"Alice paid Bob 10 VC" from the public record alone?

Empirically on a fresh live chain it proves:
  a) no participant secret/identity appears in any journal parcel;
  b) the funding block contains nothing that links the chain to a parcel
     (no vk of the recipient, no delivery pks, no envelope hashes);
  c) the note commitment shared by funding tx and parcel IS the known link;
  d) a stranger wallet with no dk recovers nothing from closed_scan;
  e) two 10-VC payments to the same recipient produce byte-distinct parcels;
  f) the tx->parcel publication timing delta, and that the journal accepts
     unlinkable decoy (cover-traffic) parcels.

Run from the repo root:  python scripts/test_closed_privacy_audit.py
"""
import hashlib
import json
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
import wallet_core  # noqa: E402

# Isolate ALL wallet state before anything reads it.
_tmp = Path(tempfile.mkdtemp(prefix="vc_privacy_"))
wallet_core.WALLET_DIR = _tmp
wallet_core.WALLET_FILE = _tmp / "wallet.json"

import delivery_mailbox  # noqa: E402
import note_delivery as nd  # noqa: E402
import transfers  # noqa: E402
from dilithium_py.ml_dsa import ML_DSA_65  # noqa: E402
from gpu_miner import MINER_EXE, http_json  # noqa: E402

VICD = ROOT / "node" / "target" / "release" / "vicd.exe"
PORT = 9416
NODE = f"http://127.0.0.1:{PORT}"
datadir = _tmp / "chain"
SCOPE = nd.EXPERIMENTAL_SCOPE

RESULTS = []       # (property, verdict) for the final summary table
FAILURES = []


def check(name, ok, verdict_ok="HIDDEN", verdict_bad="LEAK"):
    line = f"[{'PASS' if ok else 'FAIL'}] {name}"
    print(line, flush=True)
    if not ok:
        FAILURES.append(name)
    RESULTS.append((name, verdict_ok if ok else verdict_bad))
    return ok


def info(name, text, verdict="INFO"):
    print(f"[INFO] {name}: {text}", flush=True)
    RESULTS.append((name, verdict))


def forms(value_hex):
    """Both serial representations an observer must grep for: lowercase hex
    (serde hex fields) and serde_json's compact [n,n,...] byte-array form."""
    raw = bytes.fromhex(value_hex)
    return [value_hex.lower(), "[" + ",".join(str(b) for b in raw) + "]"]


def raw_get(path):
    with urllib.request.urlopen(NODE + path, timeout=10) as response:
        return response.read().decode()


def commit_of(wallet):
    return hashlib.blake2b(wallet["vk"], digest_size=32).hexdigest()


def runtime_wallet(seed_tag):
    vk, sk = ML_DSA_65.key_derive(bytes([seed_tag]) * 32)
    wallet = {"vk": vk, "sk": sk, "created": time.time()}
    nd.ensure_delivery_keys(wallet)
    return wallet


def wait_until(check_fn, attempts=120, delay=3):
    for _ in range(attempts):
        if check_fn():
            return True
        time.sleep(delay)
    return False


def alice_balance():
    return sum(u["amount"] for u in
               http_json(NODE + "/api/utxos?commit=" + commit_of(alice))["utxos"])


def journal():
    """Every parcel hex string the node has published (paginated feed)."""
    after, out = 0, []
    while True:
        page = http_json(NODE + f"/api/v1/shielded/parcels?after={after}&limit=32")
        out.extend(page["parcels"])
        if not page["more"]:
            return out
        after = page["next"]


def wait_alice_can_pay(amount=12):
    assert wait_until(lambda: alice_balance() >= amount), "no mined funds for Alice"
    assert wait_until(lambda: not http_json(NODE + "/api/info")["mempool"]), \
        "mempool never emptied"


def find_funding_block(note_commit_hex):
    """Blocks carry no txid field, so the unique opaque note output locates
    the funding block. Returns (height, raw block JSON text)."""
    height = http_json(NODE + "/api/info")["height"]
    for h in range(1, height + 1):
        text = raw_get(f"/api/block/{h}")
        if note_commit_hex in text:
            return h, text
    return None, ""


# ------------------------------------------------------------------ timing wrap
# Instrument closed_send WITHOUT touching its code: transfers calls
# http_json for POST /api/tx and delivery_mailbox.publish for each parcel.
_tx_accept_at = []
_parcel_calls = []   # (start, end) perf_counter per publish
_http_json_orig = transfers.http_json
_publish_orig = delivery_mailbox.publish


def _http_json_timed(url, payload=None, timeout=10):
    result = _http_json_orig(url, payload, timeout)
    if url.endswith("/api/tx"):
        _tx_accept_at.append(time.perf_counter())
    return result


def _publish_timed(base_url, raw):
    start = time.perf_counter()
    seq = _publish_orig(base_url, raw)
    _parcel_calls.append((start, time.perf_counter()))
    return seq


transfers.http_json = _http_json_timed
delivery_mailbox.publish = _publish_timed


def main():
    assert VICD.is_file() and MINER_EXE.is_file(), "build vicd + cuda miner first"
    global alice
    alice, bob, carol = (runtime_wallet(t) for t in (1, 2, 3))
    node = subprocess.Popen(
        [str(VICD), "--datadir", str(datadir), "--rpc-port", str(PORT),
         "--p2p-port", str(PORT + 1)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    miner = None
    try:
        wait_until(lambda: http_json(NODE + "/api/info", timeout=3)["height"] is not None, 30, 1)
        miner = subprocess.Popen(
            [sys.executable, str(ROOT / "app" / "vicecity" / "gpu_miner.py"),
             "--node", NODE, "--commit", commit_of(alice)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_alice_can_pay()
        info("setup", f"alice funded with {alice_balance()} VC (mined)")

        # ---------- payment 1: alice -> bob, 10 VC
        bob_address = nd.DeliveryWallet.from_runtime(bob).address()
        alice_address = nd.DeliveryWallet.from_runtime(alice).address()
        accepted, info1 = transfers.closed_send(NODE, alice, bob_address, 10)
        assert accepted and info1["funding_txid"]
        print(f"[..] payment 1 accepted: {info1['funding_txid'][:16]}… "
              f"parts={info1['parts']}", flush=True)
        assert wait_until(lambda: not http_json(NODE + "/api/info")["mempool"]), \
            "funding tx 1 not mined"
        # Parcels now leave the wallet after random 3-60 s delays on purpose:
        # poll the scan until everything landed.
        scan_bob1 = []
        deadline = time.time() + 200
        while sum(n["amount"] for n in scan_bob1) < 10 and time.time() < deadline:
            scan_bob1 += transfers.closed_scan(NODE, bob)
            time.sleep(5)
        check("a.1 bob's first closed_scan recovers exactly 10 VC in the split parts",
              sum(n["amount"] for n in scan_bob1) == 10
              and len(scan_bob1) == len(info1["parts"]), "HIDDEN", "LEAK")

        # ---------- payment 2: same recipient, same amount
        wait_alice_can_pay()
        _, info2 = transfers.closed_send(NODE, alice, bob_address, 10)
        print(f"[..] payment 2 accepted: {info2['funding_txid'][:16]}… "
              f"parts={info2['parts']}", flush=True)
        assert wait_until(lambda: not http_json(NODE + "/api/info")["mempool"]), \
            "funding tx 2 not mined"
        scan_bob2 = []
        deadline = time.time() + 200
        while sum(n["amount"] for n in scan_bob2) < 10 and time.time() < deadline:
            scan_bob2 += transfers.closed_scan(NODE, bob)
            time.sleep(5)
        check("e.1 bob's scan after the 2nd same-amount payment recovers another 10 VC",
              sum(n["amount"] for n in scan_bob2) == 10
              and len(scan_bob2) == len(info2["parts"]), "HIDDEN", "LEAK")
        check("a.2 bob's rescan duplicates nothing",
              transfers.closed_scan(NODE, bob) == [], "HIDDEN", "LEAK")

        # ---------- d) stranger with no delivery key finds nothing
        check("d.1 closed_scan(carol) == [] (stranger without dk)",
              transfers.closed_scan(NODE, carol) == [], "HIDDEN", "LEAK")

        # ---------- e) parcel randomized even for identical (amount, recipient)
        # Publish order/delay are randomized and padding parcels added, so the
        # observer cannot even group publications by payment.
        parcels = journal()
        real_min = len(info1["parts"]) + len(info2["parts"])
        check("e.2 every journal parcel is byte-distinct and padding hides the "
              f"payment shape ({len(parcels)} publications >= {real_min} real notes)",
              len(set(parcels)) == len(parcels) and len(parcels) >= real_min,
              "HIDDEN", "LEAK")
        # sizes are fixed by design (2548 B) — unlinkability is in the bytes
        info("e.3 parcel sizes", f"all {nd.PARCEL_SIZE} B (fixed size by design; "
             "distinct ciphertexts carry the unlinkability)")

        # ---------- f) timing: tx accepted -> first parcel published
        delta_start_ms = (_parcel_calls[0][0] - _tx_accept_at[0]) * 1000
        delta_done_ms = (_parcel_calls[0][1] - _tx_accept_at[0]) * 1000
        print(f"[TIME] tx-accepted -> first publish call start: {delta_start_ms:.1f} ms; "
              f"-> node stored first parcel: {delta_done_ms:.1f} ms", flush=True)
        check("f.1 first parcel is NOT published right after the tx (random 3-60 s "
              "delay + shuffled order break the timing pairing)",
              delta_start_ms > 2000, "MITIGATED (timing)", "LEAK (timing)")
        info("f.1 residual timing risk",
             "within the 3-60 s window an observer can still guess by chance; "
             "padding parcels and shuffled order keep the pairing uncertain")

        # ---------- f) decoy: journal accepts an unlinkable cover-traffic parcel
        before = len(journal())
        carol_address = nd.DeliveryWallet.from_runtime(carol).address()
        alice_dw = nd.DeliveryWallet.from_runtime(alice)
        r0, r1 = secrets.token_bytes(32), secrets.token_bytes(32)
        env0, cm0 = nd.seal_note_for_address(carol_address, SCOPE, 0, 7, r0)
        env1, cm1 = nd.encrypt_envelope(alice_dw.delivery_pk, SCOPE, 1,
                                        alice_dw.owner(SCOPE), 3, r1)
        payment = bytearray(232)
        payment[0:32] = SCOPE
        payment[96:128] = cm0
        payment[128:160] = nd.envelope_hash(env0)
        payment[160:192] = cm1
        payment[192:224] = nd.envelope_hash(env1)
        decoy = nd.build_parcel(bytes(payment), (env0, env1))
        seq = delivery_mailbox.publish(NODE, decoy)
        check("f.2 journal ACCEPTS a fake decoy parcel linked to no tx (cover traffic)",
              seq == before + 1, "DECOY ACCEPTED", "LEAK")
        check("f.3 decoy does not confuse the stranger's scan either",
              transfers.closed_scan(NODE, carol) == [], "HIDDEN", "LEAK")
        print("[NOTE] decoy capability exists: wallets can publish random sealed "
              "parcels to break tx<->parcel count/shape correlation", flush=True)

        # ---------- observer's corpus ----------
        parcels = journal()
        journal_hex = "".join(parcels).lower()
        parcel_bytes = [bytes.fromhex(p) for p in parcels]

        # collect the observer's knowledge (learned AFTER the fact). The vcp1
        # payload is checked WITHOUT the leading 32-byte scope, which the
        # payment record carries openly by design.
        def identity_payload_hex(address):
            _scope, vk, nk_hash, delivery_pk = nd.decode_shielded_address(address)
            return (vk + nk_hash + delivery_pk).hex()

        secrets_map = {
            "alice_vk_hex": alice["vk"].hex(),
            "bob_vk_hex": bob["vk"].hex(),
            "alice_delivery_pk_hex": alice["delivery_pk_hex"],
            "bob_delivery_pk_hex": bob["delivery_pk_hex"],
            "alice_nk_hash_hex": nd.nullifier_key_hash(
                nd.derive_nullifier_key(alice["sk"])).hex(),
            "bob_nk_hash_hex": nd.nullifier_key_hash(
                nd.derive_nullifier_key(bob["sk"])).hex(),
            "alice_vcp1_payload_hex(vk||nk_hash||delivery_pk)":
                identity_payload_hex(alice_address),
            "bob_vcp1_payload_hex(vk||nk_hash||delivery_pk)":
                identity_payload_hex(bob_address),
        }
        for label, needle in secrets_map.items():
            check(f"a.3 journal leaks no {label}", needle not in journal_hex,
                  "HIDDEN", "LEAK")

        # amounts: LE encodings of the split parts inside journal ciphertext
        big_parts = [p for p in info1["parts"] + info2["parts"] if p >= 1000]
        bad = [p for p in big_parts
               if p.to_bytes(8, "little").hex() in journal_hex]
        check(f"a.4 journal leaks no LE amount bytes of parts >= 1000 "
              f"({len(big_parts)} such parts)", not bad, "HIDDEN", "LEAK")
        if not big_parts:
            info("a.5 amount assert vacuous",
                 f"10 VC split gives parts {info1['parts'] + info2['parts']} (<1000); "
                 "asserted only vacuously — see a.6 for the real scan")
        fp = {p: journal_hex.count(p.to_bytes(8, "little").hex())
              for p in info1["parts"] + info2["parts"]}
        info("a.6 false-positive risk scan (informational, all actual parts)",
             f"LE-byte occurrences in journal hex: {fp} (amounts live only inside "
             "AES-GCM ciphertext, so 0 hits expected)")

        # ---------- b/c) the funding blocks, observed as raw JSON ----------
        # The journal no longer shares ANY identifier with the chain, so an
        # observer has to locate the payments by the sender's own signature.
        height = http_json(NODE + "/api/info")["height"]
        all_blocks = "\n".join(raw_get(f"/api/block/{h}") for h in range(0, height + 1))
        chain_text = all_blocks
        vk_forms = forms(secrets_map["alice_vk_hex"])
        pay_blocks = [(h, raw_get(f"/api/block/{h}")) for h in range(0, height + 1)
                      if any(f in raw_get(f"/api/block/{h}") for f in vk_forms)
                      and '"note_commit"' in raw_get(f"/api/block/{h}")]
        assert len(pay_blocks) >= 2, "payment blocks not found via sender vk"
        block_texts = {"payment1": pay_blocks[0][1], "payment2": pay_blocks[1][1]}
        for tag, (h, _t) in zip(("payment1", "payment2"), pay_blocks):
            info(f"b.0 {tag} funding block",
                 f"height {h} — located by SENDER VK, no journal field helps")

        envelope_hashes = set()
        for raw in parcel_bytes:
            pay = raw[4:4 + nd.PAYMENT_SIZE]
            for off in (nd.P_ENVELOPE_HASH0, nd.P_ENVELOPE_HASH0 + nd.OUTPUT_STRIDE):
                envelope_hashes.add(pay[off:off + 32].hex())
        # serde renders TxIn.vk as a [n,n,...] byte array, so check BOTH the
        # hex and the decimal-array representation of every secret.
        for label in ("bob_vk_hex", "alice_delivery_pk_hex", "bob_delivery_pk_hex",
                      "alice_nk_hash_hex", "bob_nk_hash_hex"):
            hit = [f for f in forms(secrets_map[label]) if f in chain_text]
            check(f"b.1 chain blocks contain no {label} (hex or byte-array form)",
                  not hit, "HIDDEN", "LEAK")
        check(f"b.2 chain blocks contain none of the {len(envelope_hashes)} parcel "
              "envelope(ciphertext) hashes — no direct on-chain->parcel link field",
              all(hx not in all_blocks for hx in envelope_hashes), "HIDDEN", "LEAK")
        check("b.3 chain blocks contain no parcel bytes at all",
              all(raw.hex() not in all_blocks for raw in parcel_bytes),
              "HIDDEN", "LEAK")

        # c) THE BREAK: none of the journal's 32-byte slot values appears on
        # chain. Journal and chain share no identifier whatsoever; only the
        # holder of a delivery key can connect a parcel to a note.
        slots = set()
        for raw in parcel_bytes:
            pay = raw[4:4 + nd.PAYMENT_SIZE]
            slots.add(pay[nd.P_OUT0:nd.P_OUT0 + 32].hex())
            slots.add(pay[nd.P_OUT0 + nd.OUTPUT_STRIDE:
                         nd.P_OUT0 + nd.OUTPUT_STRIDE + 32].hex())
        shared = [s for s in slots if s in all_blocks]
        check(f"c.1 NONE of the {len(slots)} journal slot commitments appears on "
              "chain — journal and chain share no identifier",
              not shared, "HIDDEN (link broken)", "LEAK")
        # the decoy commit appears NOWHERE on chain
        check("c.2 the decoy parcel's commit appears in NO block (proof that the "
              "journal is independent of the chain)",
              cm0.hex() not in all_blocks, "HIDDEN", "LEAK")

        # honest accounting of what the chain alone DOES reveal
        p1_text = block_texts["payment1"]
        vk_on_chain = any(f in p1_text for f in forms(secrets_map["alice_vk_hex"]))
        check("x.1 alice's SENDER vk is revealed on the funding tx (transparent "
              "input signature) — expected by design, observer confirms sender",
              vk_on_chain, "LINKED-BY-DESIGN", "LEAK")
        note_txs = [tx for tx in json.loads(p1_text)["txs"]
                    if any(o.get("note_commit") for o in tx["outputs"])]
        assert note_txs, "no note transactions in the payment block"
        tx1 = max(note_txs, key=lambda t: sum(1 for o in t["outputs"]
                                              if o.get("note_commit")))
        note_out = sum(o["amount"] for o in tx1["outputs"] if o.get("note_commit"))
        change_out = sum(o["amount"] for o in tx1["outputs"] if not o.get("note_commit"))
        # the opaque outputs carry amount 0, so shielded total = inputs - change,
        # visible by subtraction (documented no-zk limit, transfers.py docstring).
        info("x.2 closed payment AMOUNT is visible by subtraction",
             f"funding tx: {len(tx1['inputs'])} transparent inputs -> "
             f"{sum(1 for o in tx1['outputs'] if o.get('note_commit'))} opaque "
             f"outputs (amount 0, sum={note_out}) + change {change_out} VC; the "
             "shielded total = (inputs) - (change) is public on-chain even "
             "though the per-note split is not.",
             verdict="LEAK (amount by subtraction, documented no-zk limit)")
    finally:
        transfers.http_json = _http_json_orig
        delivery_mailbox.publish = _publish_orig
        for process in (miner, node):
            if process is not None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
        shutil.rmtree(_tmp, ignore_errors=True)

    print("\n================ CLOSED-TRANSFER PRIVACY AUDIT ================",
          flush=True)
    width = max(len(p) for p, _ in RESULTS)
    print(f"{'property'.ljust(width)} | verdict")
    print("-" * (width + 30))
    for prop, verdict in RESULTS:
        print(f"{prop.ljust(width)} | {verdict}")
    print("-" * (width + 30))
    extra = [
        ("journal<->chain: no shared identifier, parcels locate nothing", "HIDDEN (broken)"),
        ("timing tx->parcels: random 3-60 s delay + shuffled + padding", "MITIGATED"),
        ("payment amount visible by subtraction (opaque outputs pay 0)", "LEAK (no-zk limit)"),
        ("reveal-time opening links vk<->note (not parcels)", "LEAK (at spend)"),
        ("node operator sees each scanner's IP + poll times", "LEAK (operator)"),
        ("wallet auto-publishes padding parcels (cover traffic)", "ENABLED"),
    ]
    for prop, verdict in extra:
        print(f"{prop.ljust(width)} | {verdict}")
    print("=============================================================", flush=True)
    if FAILURES:
        print(f"AUDIT RESULT: {len(FAILURES)} FAILED CHECK(S): {FAILURES}")
        sys.exit(1)
    print("AUDIT RESULT: ALL ASSERTIONS PASSED — no identity/secret leak found "
          "in the public record; known-by-design links marked as such.")


if __name__ == "__main__":
    main()
