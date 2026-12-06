"""Adversarial observer/actor privacy audit of the VC Tier-3 shielded pool.

Observer model: a chain observer with FULL read access to the public record —
every block JSON (GET /api/block/N), the whole /api/pool/stream replay and
GET /api/info — who learns every participant's public identity (wallet vks,
delivery keys, vcp1 addresses, every note opening from the wallet files)
AFTER the fact. Question: what can the observer learn about "alice paid bob
6 from the pool" from the public record alone?

Scenario (fresh chain, rpc 9422, --dev-pool-no-verify + the receipt-injection
trick from test_pool_live.py — this audit is about DATA LEAKAGE in the public
record, not proof soundness, which is pool_flow.rs / SPEC-v2 territory):

    alice (mined) deposits 10 VC fee 0; alice transfers 6 to bob (change 4);
    bob pays carol 4 (change 2); carol exits 4 (fee 0).
    Same-amount contrast on the SAME chain: dave deposits 6 and pays erin 6
    (an amount/path identical in shape to alice->bob).
    Then a tiny Tier-2 closed payment + reveal is replayed on a SECOND fresh
    chain (rpc 9424) to demonstrate what Tier-3 removed: the Tier-2 REVEAL
    event publishes vk + amount + a linkable note opening.

Ends with the two-column table + "AUDIT RESULT"; a genuine leak exits nonzero.
Wallet files are patched into a temp directory — the user's wallet is not
touched. Run from the repo root:
    python scripts/test_tier3_privacy_audit.py
"""
import os
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "vicecity"))
import wallet_core  # noqa: E402

# Isolate ALL wallet state before anything reads it.
_tmp = Path(tempfile.mkdtemp(prefix="vc_tier3_audit_"))

import note_delivery as nd  # noqa: E402
import pool_model  # noqa: E402
import pool_prove  # noqa: E402
import transfers  # noqa: E402
from specs.shielded_pool import payment_model as pm  # noqa: E402
from dilithium_py.ml_dsa import ML_DSA_65  # noqa: E402
from gpu_miner import MINER_EXE, http_json  # noqa: E402

VICD = Path(os.environ.get("VC_TEST_VICD", ROOT / "node" / "target" / "release" / "vicd.exe"))
PORT_T3, PORT_T2 = 9422, 9424
T2_SCOPE = nd.EXPERIMENTAL_SCOPE  # Tier-2 chain only

RESULTS = []       # (property, verdict) for the final summary table
FAILURES = []

# --- M2b proof injection (the same trick as test_pool_live.py) -----------------
PROVED = []


def fake_prove(payment: bytes, witness: bytes) -> str:
    assert len(payment) == 284 and payment[0] == 2 and payment[1] in (0, 1, 2)
    pm.check_wallet_witness_v2(payment, witness)
    PROVED.append(payment.hex())
    return "AAAA"


pool_prove.prove = fake_prove

# --- wallet read-traffic recorder (the GET-recorder idea of test_pool_live) ----
GETS = []
_real_http_json = transfers.http_json


def recording_http_json(url, payload=None, **kw):
    if payload is None:
        GETS.append(url)
    return _real_http_json(url, payload, **kw)


transfers.http_json = recording_http_json

HEX64 = re.compile(r"[0-9a-fA-F]{64}")


# ---------------------------------------------------------------- verdict plumbing

def check(name, ok, verdict_ok="HIDDEN", verdict_bad="LEAK", detail=""):
    line = f"[{'PASS' if ok else 'FAIL'}] {name}"
    if detail:
        line += f"  ({detail})"
    print(line, flush=True)
    if not ok:
        FAILURES.append(name)
    RESULTS.append((name, verdict_ok if ok else verdict_bad))
    return ok


def info(name, text, verdict="INFO"):
    print(f"[INFO] {name}: {text}", flush=True)
    RESULTS.append((name, verdict))


def fail(name, detail=""):
    line = f"[FAIL] {name}" + (f"  ({detail})" if detail else "")
    print(line, flush=True)
    FAILURES.append(name)
    RESULTS.append((name, "AUDIT-SETUP-ERROR"))


# ---------------------------------------------------------------- helpers

def forms(value_hex):
    """Both serial representations an observer must grep for: lowercase hex
    (serde hex fields) and serde_json's compact [n,n,...] byte-array form."""
    raw = bytes.fromhex(value_hex)
    return [value_hex.lower(), "[" + ",".join(str(b) for b in raw) + "]"]


def any_form(value_hex, text):
    return [f for f in forms(value_hex) if f in text]


def raw_get(url, path):
    with urllib.request.urlopen(url + path, timeout=15) as response:
        return response.read().decode()


def runtime_wallet(seed_tag):
    vk, sk = ML_DSA_65.key_derive(bytes([seed_tag]) * 32)
    wallet = {"vk": vk, "sk": sk, "created": time.time()}
    nd.ensure_delivery_keys(wallet)
    return wallet


def commit_of(wallet):
    return hashlib.blake2b(wallet["vk"], digest_size=32).hexdigest()


def use_wallet_home(tag):
    home = _tmp / tag
    home.mkdir(parents=True, exist_ok=True)
    wallet_core.WALLET_DIR = home
    wallet_core.WALLET_FILE = home / "wallet.json"


def wait_until(fn, attempts=120, delay=3):
    for _ in range(attempts):
        try:
            if fn():
                return True
        except (OSError, KeyError, StopIteration):
            pass
        time.sleep(delay)
    return False


def mined(url):
    return wait_until(lambda: http_json(url + "/api/info", timeout=4)["mempool"] == 0)


def utxo_total(url, commit):
    return sum(u["amount"] for u in
               http_json(url + "/api/utxos?commit=" + commit, timeout=5)["utxos"])


def pool_total(url):
    return http_json(url + "/api/pool/info", timeout=4)["total"]


def start_node(port, pool=True):
    """vicd (+ --dev-pool-no-verify) on a fresh datadir."""
    datadir = _tmp / f"chain{port}"
    args = [str(VICD), "--datadir", str(datadir), "--rpc-port", str(port),
            "--p2p-port", str(port + 1)]
    if pool:
        args.append("--dev-pool-no-verify")
    node = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    assert wait_until(
        lambda: http_json(url + "/api/info", timeout=3)["height"] is not None,
        30, 1), "node did not start"
    return node


def start_miner(port, commit):
    """ONE GPU miner process at a time (the test_pool_live premise): two
    concurrent miners fork a single node constantly and a disconnected block
    silently drops its wallet txs from the mempool (node.rs removes mempool
    entries only when a block is accepted), so pool ops would vanish."""
    return subprocess.Popen(
        [sys.executable, str(ROOT / "app" / "vicecity" / "gpu_miner.py"),
         "--node", f"http://127.0.0.1:{port}", "--commit", commit],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop(*procs):
    for process in procs:
        if process is not None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


def assert_pool_only_reads(since):
    """Wallet pool traffic must be pool/info + pool/stream only — and the URL
    may never carry a 64-hex commit or a vcp1 address. Offender or None."""
    for url in GETS[since:]:
        if not re.match(r"http://127\.0\.0\.1:\d+/api/pool/(info|stream)", url):
            return url
        if HEX64.search(url) or "vcp1" in url:
            return url
    return None


# 284-byte v2 journal field table (specs/shielded_pool/SPEC-v2.md)
JOURNAL_OFFSETS = {"scope": (4, 36), "anchor": (36, 68), "nullifier": (68, 100),
                   "out0": (100, 132), "envhash0": (132, 164),
                   "out1": (164, 196), "envhash1": (196, 228),
                   "exit_dest": (228, 260)}


def journal_fields(pay_hex):
    p = bytes.fromhex(pay_hex)
    f = {name: p[a:b].hex() for name, (a, b) in JOURNAL_OFFSETS.items()}
    f["version"], f["kind"] = p[0], p[1]
    f["reserved"] = (p[2], p[3])
    f["exit_amount"] = int.from_bytes(p[260:268], "little")
    f["deposit_total"] = int.from_bytes(p[268:276], "little")
    f["fee"] = int.from_bytes(p[276:284], "little")
    return f


def pool_tx_iter(url, height=None):
    """(height, tx, journal|None) for every pool tx of the chain so far."""
    if height is None:
        height = http_json(url + "/api/info")["height"]
    for h in range(1, height + 1):
        block = json.loads(raw_get(url, f"/api/block/{h}"))
        for tx in block["txs"]:
            journal = tx.get("pool_payment")
            ps = next((i["proof_spend"] for i in tx["inputs"]
                       if i.get("proof_spend")), None)
            if ps:
                journal = ps["payment"]
            if journal or any(o.get("pool_out") for o in tx["outputs"]):
                yield h, tx, journal


def find_spend_journal(url, nf_hex):
    """The 284-byte journal of the spend whose nullifier rides in prev_txid."""
    for _h, tx, j in pool_tx_iter(url):
        for i in tx["inputs"]:
            if i.get("proof_spend") and i["prev_txid"] == nf_hex:
                return i["proof_spend"]["payment"]
    raise AssertionError(f"spend journal for nullifier {nf_hex[:12]} not found")


def capture_corpus(url):
    """The observer's full public corpus: every block JSON, the complete
    /api/pool/stream replay (all pages, raw text) and GET /api/info."""
    height = http_json(url + "/api/info")["height"]
    blocks = {h: raw_get(url, f"/api/block/{h}") for h in range(height + 1)}
    stream_pages, after = [], -1
    while True:
        page = raw_get(url, f"/api/pool/stream?after={after}&limit=20")
        stream_pages.append(page)
        parsed = json.loads(page)
        if not parsed["more"]:
            break
        after = parsed["next"]
    info_json = json.loads(raw_get(url, "/api/info"))
    blocks_text = "\n".join(blocks[h] for h in sorted(blocks))
    stream_text = "\n".join(stream_pages)
    return {
        "height": height, "blocks": blocks,
        "blocks_parsed": {h: json.loads(t) for h, t in blocks.items()},
        "blocks_text": blocks_text,
        "stream_records": [r for p in stream_pages for r in json.loads(p)["blocks"]],
        "stream_text": stream_text,
        "info": info_json, "info_text": json.dumps(info_json),
        "corpus": blocks_text + "\n" + stream_text + "\n" + json.dumps(info_json),
    }


# =============================================================== Tier-3 scenario

def run_tier3():
    """The pool scenario on a fresh chain; returns (state, node process)."""
    parties = {name: runtime_wallet(tag)
               for name, tag in (("alice", 1), ("bob", 2), ("carol", 3),
                                 ("dave", 4), ("erin", 5))}
    url = f"http://127.0.0.1:{PORT_T3}"
    procs = []
    state = {"ops": [], "notes": {}, "scan_windows": {}, "times": {}}
    try:
        use_wallet_home("aliceT3")
        node = start_node(PORT_T3)
        procs.append(node)
        miner = start_miner(PORT_T3, commit_of(parties["alice"]))
        assert wait_until(lambda: utxo_total(
            url, commit_of(parties["alice"])) >= 12), "no mined funds for alice"
        stop(miner)
        miner = start_miner(PORT_T3, commit_of(parties["dave"]))
        assert wait_until(lambda: utxo_total(
            url, commit_of(parties["dave"])) >= 6), "no mined funds for dave"
        stop(miner)
        # single keeper miner from here: confirms the six ops without forks
        procs.append(start_miner(PORT_T3, commit_of(parties["alice"])))
        genesis = transfers.pool_genesis_id(url)
        scope = transfers.pool_scope_of(genesis)
        assert http_json(url + "/api/pool/info")["scope"] == scope.hex()
        state["url"], state["genesis"], state["scope"] = url, genesis, scope

        def do_scan(name):
            """Scan with the party's wallet; record the read window + notes."""
            use_wallet_home(name + "T3")
            mark = len(GETS)
            found = transfers.pool_scan(url, parties[name], genesis)
            state["scan_windows"][name] = (mark, len(GETS),
                                           assert_pool_only_reads(mark))
            state["notes"][name] = [n for n in wallet_core.load_notes()
                                    if n.get("pool")]
            return found

        def do_op(desc, do, pred, max_tries=4):
            """Run a pool op; if its effect never reaches the chain (a two-
            miner fork race can orphan a block with it), resubmit. Safe:
            retries fire only with an EMPTY mempool and the effect absent,
            and a duplicate spend would be rejected by the nullifier guard."""
            for attempt in range(1, max_tries + 1):
                do()
                assert mined(url), f"{desc} never left the mempool"
                if wait_until(pred, 25, 1):
                    return attempt
                print(f"[..] {desc} lost to an orphaned block, resubmitting "
                      f"(attempt {attempt + 1})", flush=True)
            raise AssertionError(f"{desc} never reached the chain")

        def journal_on_chain(pay_hex):
            def pred():
                try:
                    return any(j == pay_hex for _h, _t, j in pool_tx_iter(url))
                except (AssertionError, OSError, KeyError):
                    return False
            return pred

        def spend_on_chain(get_nf):
            """True once the spend's nullifier rides a proof input on chain."""
            def pred():
                try:
                    find_spend_journal(url, get_nf())
                    return True
                except (AssertionError, OSError, KeyError):
                    return False
            return pred

        # ---- alice deposits 10 VC, fee 0
        alice_in = utxo_total(url, commit_of(parties["alice"]))
        state["times"]["alice_deposit"] = time.time()
        dep_box = {}

        def do():
            dep_box["r"] = transfers.pool_deposit(url, parties["alice"],
                                                  genesis, 10, 0)
        do_op("alice deposit", do, lambda: pool_total(url) == 10)
        accepted, dep = dep_box["r"]
        state["ops"].append({"name": "alice-deposit", "kind": 2, "party": "alice",
                             "payment": dep["payment"],
                             "change_out": alice_in - 10})
        assert [f["amount"] for f in do_scan("alice")] == [10]
        alice_note10 = next(n for n in wallet_core.load_notes()
                            if n.get("pool") and n["amount"] == 10)

        # ---- alice transfers 6 to bob (change 4)
        bob_address = nd.DeliveryWallet.from_runtime(parties["bob"]).address(scope)
        state["times"]["alice_send"] = time.time()
        s_box = {}

        def do():
            s_box["r"] = transfers.pool_send(url, parties["alice"], genesis,
                                             bob_address, 6, 0)
        do_op("alice->bob", do, spend_on_chain(
            lambda: s_box["r"][1]["nullifier"]))
        state["ops"].append({"name": "alice-bob", "kind": 0, "party": "alice",
                             "payment": find_spend_journal(
                                 url, s_box["r"][1]["nullifier"])})

        # ---- bob scans (read window), pays carol 4 (change 2)
        assert [f["amount"] for f in do_scan("bob")] == [6]
        bob_note6 = next(n for n in wallet_core.load_notes()
                         if n.get("pool") and n["amount"] == 6)
        carol_address = nd.DeliveryWallet.from_runtime(parties["carol"]).address(scope)
        state["times"]["bob_send"] = time.time()

        def do():
            s_box["r"] = transfers.pool_send(url, parties["bob"], genesis,
                                             carol_address, 4, 0)
        do_op("bob->carol", do, spend_on_chain(
            lambda: s_box["r"][1]["nullifier"]))
        state["ops"].append({"name": "bob-carol", "kind": 0, "party": "bob",
                             "payment": find_spend_journal(
                                 url, s_box["r"][1]["nullifier"])})

        # ---- carol scans, exits her 4 (fee 0)
        assert [f["amount"] for f in do_scan("carol")] == [4]
        carol_note4 = next(n for n in wallet_core.load_notes()
                           if n.get("pool") and n["amount"] == 4)
        state["times"]["carol_exit"] = time.time()

        def do():
            s_box["r"] = transfers.pool_exit(url, parties["carol"], genesis,
                                             carol_note4["commit_hex"], 4, 0)
        do_op("carol exit", do,
              lambda: http_json(url + "/api/balance?commit="
                                + commit_of(parties["carol"]))["balance"] == 4)
        state["ops"].append({"name": "carol-exit", "kind": 1, "party": "carol",
                             "payment": find_spend_journal(
                                 url, s_box["r"][1]["nullifier"])})

        # ---- same-amount contrast: dave deposits 6, pays erin 6
        use_wallet_home("daveT3")
        dave_in = utxo_total(url, commit_of(parties["dave"]))
        state["times"]["dave_deposit"] = time.time()

        def do():
            dep_box["r"] = transfers.pool_deposit(url, parties["dave"],
                                                  genesis, 6, 0)
        # budget arithmetic: 10 (alice) - 4 (carol exit) + 6 (dave) = 12
        do_op("dave deposit", do, lambda: pool_total(url) == 12)
        accepted, dep = dep_box["r"]
        state["ops"].append({"name": "dave-deposit", "kind": 2, "party": "dave",
                             "payment": dep["payment"],
                             "change_out": dave_in - 6})
        assert [f["amount"] for f in do_scan("dave")] == [6]
        dave_note6 = next(n for n in wallet_core.load_notes()
                          if n.get("pool") and n["amount"] == 6)
        erin_address = nd.DeliveryWallet.from_runtime(parties["erin"]).address(scope)
        state["times"]["dave_send"] = time.time()

        def do():
            s_box["r"] = transfers.pool_send(url, parties["dave"], genesis,
                                             erin_address, 6, 0)
        do_op("dave->erin", do, spend_on_chain(
            lambda: s_box["r"][1]["nullifier"]))
        state["ops"].append({"name": "dave-erin", "kind": 0, "party": "dave",
                             "payment": find_spend_journal(
                                 url, s_box["r"][1]["nullifier"])})

        # ---- erin finds her 6; alice & bob rescan (openings become known)
        assert [f["amount"] for f in do_scan("erin")] == [6]
        use_wallet_home("aliceT3")
        transfers.pool_scan(url, parties["alice"], genesis)
        state["notes"]["alice"] = [n for n in wallet_core.load_notes()
                                   if n.get("pool")]
        assert transfers.pool_spendable(parties["alice"]) == {"total": 4,
                                                              "count": 1, "max": 4}
        use_wallet_home("bobT3")
        transfers.pool_scan(url, parties["bob"], genesis)
        state["notes"]["bob"] = [n for n in wallet_core.load_notes()
                                 if n.get("pool")]
        assert transfers.pool_spendable(parties["bob"]) == {"total": 2,
                                                            "count": 1, "max": 2}
        assert pool_total(url) == 12, "pool budget 10+6-4 must be 12"

        # stop the keeper miner: the corpus must be stable while it is read.
        stop(*procs[1:])
        time.sleep(1)
        for name in ("alice", "bob", "carol", "dave", "erin"):
            use_wallet_home(name + "T3")
            state["notes"][name] = [n for n in wallet_core.load_notes()
                                    if n.get("pool")]
        state["corpus"] = capture_corpus(url)
        state["parties"] = parties
        state["spent"] = {"alice-bob": alice_note10, "bob-carol": bob_note6,
                          "carol-exit": carol_note4, "dave-erin": dave_note6}
        return state, procs
    except Exception as exc:  # noqa: BLE001 — report, clean up, abort
        fail(f"tier-3 scenario crashed: {exc!r}")
        stop(*procs)
        raise


# ============================================================== Tier-2 contrast

def run_tier2_contrast():
    """A tiny Tier-2 closed payment + reveal on a second fresh chain: the
    contrast that shows what Tier-3 removed (the reveal event)."""
    alice2, bob2 = runtime_wallet(11), runtime_wallet(12)
    url = f"http://127.0.0.1:{PORT_T2}"
    procs = []
    try:
        use_wallet_home("aliceT2")
        node = start_node(PORT_T2, pool=False)
        procs.append(node)
        miner = start_miner(PORT_T2, commit_of(alice2))
        procs.append(miner)
        assert wait_until(lambda: utxo_total(
            url, commit_of(alice2)) >= 12), "no mined funds for alice (tier-2)"
        bob_address = nd.DeliveryWallet.from_runtime(bob2).address(T2_SCOPE)
        accepted, _cinfo = transfers.closed_send(url, alice2, bob_address, 10)
        assert accepted and mined(url)
        received = []
        deadline = time.time() + 220
        while sum(n["amount"] for n in received) < 10 and time.time() < deadline:
            received += transfers.closed_scan(url, bob2)
            time.sleep(5)
        assert sum(n["amount"] for n in received) == 10, "bob never got the notes"
        assert wait_until(lambda: [n for s, n in
                                   transfers.note_inventory(url, bob2["vk"].hex())
                                   if s == "available"], 60, 3)
        note = next(n for s, n in transfers.note_inventory(url, bob2["vk"].hex())
                    if s == "available")
        assert transfers.reveal(url, bob2, note)
        nf = transfers.nullifier(note)
        assert wait_until(lambda: http_json(
            url + "/api/nullifier_spent?nf=" + nf)["spent"]), "notifier not burned"
        assert mined(url)
        stop(miner)  # freeze the chain before capturing the contrast corpus
        time.sleep(0.5)
        return {"bob2": bob2, "note": note, "corpus": capture_corpus(url)}, procs
    except Exception as exc:  # noqa: BLE001
        fail(f"tier-2 contrast crashed: {exc!r}")
        stop(*procs)
        raise
# =================================================================== the audit

def vk_occurrences(corpus, vk_hex):
    """Where does a wallet vk appear in the parsed block corpus?
    role: 'transparent' (transparent input funding) or 'pool-owner' (the
    M1-placeholder pool-owner signature verification key on a proof input)."""
    target = list(bytes.fromhex(vk_hex))
    occ = []
    for h, block in corpus["blocks_parsed"].items():
        for tx in block["txs"]:
            for i in tx["inputs"]:
                if i.get("vk") == target:
                    occ.append((h, "pool-owner" if i.get("proof_spend")
                                else "transparent"))
    return occ


def audit_tier3(state):
    corpus, parties = state["corpus"], state["parties"]
    scope, ops = state["scope"], state["ops"]
    corpus_text = corpus["corpus"]
    notes_by_party = state["notes"]

    def corpus_pool_txs():
        for h, block in corpus["blocks_parsed"].items():
            for tx in block["txs"]:
                j = tx.get("pool_payment")
                ps = next((i["proof_spend"] for i in tx["inputs"]
                           if i.get("proof_spend")), None)
                if ps:
                    j = ps["payment"]
                if j or any(o.get("pool_out") for o in tx["outputs"]):
                    yield h, tx, j

    pool_txs = list(corpus_pool_txs())
    info("corpus", f"blocks 0..{corpus['height']} + full pool-stream replay + "
         f"/api/info; pool txs: {len(pool_txs)}; {len(PROVED)} pool proofs "
         "injected under --dev-pool-no-verify (proof soundness is "
         "pool_flow.rs / SPEC-v2 territory)")

    # ---- op lookups + the per-party secret map ----------------------------
    op_tx = {}
    for op in ops:
        op["fields"] = journal_fields(op["payment"])
        for h, tx, j in pool_txs:
            if j == op["payment"]:
                op_tx[op["name"]] = (h, tx)
        assert op["name"] in op_tx, f"{op['name']} journal missing from corpus"

    secrets_map = {}
    for name, w in parties.items():
        delivery = nd.DeliveryWallet.from_runtime(w)
        _scope, vk, nk_hash, ek = nd.decode_shielded_address(
            delivery.address(scope), scope)
        secrets_map[name] = {
            "vk_hex": w["vk"].hex(),
            "nk_hex": delivery.nullifier_key.hex(),
            "ek_hex": w["delivery_pk_hex"],
            "owner_id_hex": pool_model.owner_from_wallet(w, scope).hex(),
            "vcp1_payload_hex": (vk + nk_hash + ek).hex(),
        }

    # ---- 1. no participant secret anywhere in the public record -----------
    for name in parties:
        for field, label in (("nk_hex", "nk (nullifier key)"),
                             ("ek_hex", "ek/delivery_pk"),
                             ("owner_id_hex", "owner_id"),
                             ("vcp1_payload_hex",
                              "vcp1 payload fragment vk||nk_hash||ek")):
            hit = any_form(secrets_map[name][field], corpus_text)
            check(f"1.{name} {label} leaks nowhere in the corpus "
                  "(hex or byte-array form)", not hit, detail=str(hit))

    # the op's OWN published bytes carry no secret (journal/receipt/prev_txid/
    # pool_out — parsed structures serialized, not just the raw text)
    for op in ops:
        _h, tx = op_tx[op["name"]]
        blob = (json.dumps(op["fields"]) + json.dumps(
            [i.get("proof_spend") for i in tx["inputs"]
             if i.get("proof_spend")]) + json.dumps(
            [i["prev_txid"] for i in tx["inputs"]]) + json.dumps(
            [o.get("pool_out") for o in tx["outputs"]
             if o.get("pool_out")])).lower().replace('"', "")
        offenders = [f"{n}.{f}" for n, smap in secrets_map.items()
                     for f in ("nk_hex", "ek_hex", "owner_id_hex",
                               "vcp1_payload_hex", "vk_hex")
                     if smap[f] in blob]
        check(f"1.{op['name']} publishes no party secret and no vk inside its "
              "own journal / receipt / nullifier / pool_out fields",
              not offenders, detail=str(offenders))

    # THE key Tier-3 property: a spend never references what it consumed
    for op_name, note in state["spent"].items():
        tx_text = json.dumps(op_tx[op_name][1])
        check(f"1.{op_name} reveals NO commitment of the note it consumed "
              f"(spent commit {note['commit_hex'][:12]}… absent from the spend "
              "tx — Tier-2 contrast: its reveal publishes the full opening)",
              note["commit_hex"] not in tx_text,
              verdict_ok="HIDDEN (no opening at spend)",
              verdict_bad="LEAK (opening)")

    # wallet-known openings: rho, 72-byte note record, LE amounts, positions
    all_notes = [(name, n) for name, ns in notes_by_party.items() for n in ns]
    rho_hits, tuple_hits = [], []
    for name, n in all_notes:
        if any_form(n["rho_hex"], corpus_text):
            rho_hits.append(n["commit_hex"][:12])
        note_record = (secrets_map[name]["owner_id_hex"]
                       + n["amount"].to_bytes(8, "little").hex() + n["rho_hex"])
        if any_form(note_record, corpus_text):
            tuple_hits.append(n["commit_hex"][:12])
    check("1.rho (note randomness) of every wallet-known note appears nowhere "
          "in the corpus (hex or byte-array)", not rho_hits,
          detail=str(rho_hits))
    check("1.the 72-byte note_record tuple owner||value||rho appears nowhere "
          "in the corpus for any note", not tuple_hits, detail=str(tuple_hits))

    journal_hexes = [j for (_h, _t, j) in pool_txs if j]
    legit = set()
    for op in ops:
        f = op["fields"]
        if f["kind"] == 2:
            legit |= {f["deposit_total"].to_bytes(8, "little").hex()}
        if f["kind"] == 1:
            legit |= {f["exit_amount"].to_bytes(8, "little").hex()}
        if f["kind"] == 0:
            check(f"1.transfer {op['name']} journal carries NO amount field "
                  "(exit_amount=deposit_total=fee=0 — the payment total is "
                  "never published)",
                  f["exit_amount"] == f["deposit_total"] == f["fee"] == 0)
        check(f"1.{op['name']} fee == 0 in the journal (fee channel closed)",
              f["fee"] == 0)
    words = sorted({n["amount"].to_bytes(8, "little").hex()
                    for _n, n in all_notes if n["amount"]}
                   | {n["pool_position"].to_bytes(8, "little").hex()
                      for _n, n in all_notes if n["pool_position"]})
    # Coinbase inputs embed hex(u64 LE height) ("coinbase:0200000000000000"):
    # a PUBLIC block counter, not an amount channel — remove it before the
    # sweep so height words 2,3,4,... do not masquerade as note amounts.
    corpus_amounts = re.sub(r"coinbase:[0-9a-f]{16}", "coinbase:",
                            corpus_text.lower())
    stray = []
    for word in words:
        corpus_occ = corpus_amounts.count(word)
        journal_occ = sum(j.lower().count(word) for j in journal_hexes)
        if corpus_occ != journal_occ or (journal_occ and word not in legit):
            stray.append(f"{word}(corpus:{corpus_occ} journal:{journal_occ})")
    info("1.amount/position words",
         f"{len(words)} LE words checked (per-note amounts + nonzero merkle "
         f"positions); the only legitimate corpus occurrences are journal "
         f"amount slots {sorted(legit)}; note the position-4 word collides "
         "byte-for-byte with exit_amount=4 (vacuous for that one value)")
    check("1.no per-note amount or merkle position leaks outside the by-design "
          "deposit_total/exit_amount/fee journal slots", not stray,
          detail=str(stray))

    # spender vk per op: absent from the ENTIRE corpus, except that a DEPOSIT
    # inherently reveals the sender's vk as its transparent funding input
    vk_report = {}
    for name in parties:
        vk_report[name] = vk_occurrences(corpus, secrets_map[name]["vk_hex"])
    for op in ops:
        name = op["party"]
        occ = vk_report[name]
        pool_occ = sorted({h for h, role in occ if role == "pool-owner"})
        trans_occ = sorted({h for h, role in occ if role == "transparent"})
        if op["kind"] == 2:
            # a deposit's transparent funding input MUST reveal the sender's
            # vk (the node verifies that signature): inherent bridge channel,
            # the same LINKED-BY-DESIGN row the Tier-2 audit carries as x.1.
            dep_h = op_tx[op["name"]][0]
            check(f"1.{op['name']} deposit tx itself reveals {name}'s vk ONLY "
                  "as the transparent funding input (by-design bridge channel; "
                  "the pool-SPEND spender-vk rows grade every other vk "
                  "placement)",
                  trans_occ in ([], [dep_h]),
                  verdict_ok="LINKED-BY-DESIGN (transparent funding)",
                  detail=f"vk at transparent@{trans_occ}; pool-owner "
                  f"occurrences {pool_occ} graded on the spend rows")
        else:
            # A spend leaks the spender iff their vk appears in a POOL role
            # (proof-input verification key) or outside the party's own
            # transparent deposit funding — deposit funding is graded
            # LINKED-BY-DESIGN on the deposit row above (§4.8 sender bridge).
            dep_block = {o["party"]: op_tx[o["name"]][0]
                         for o in ops if o["kind"] == 2}
            allowed = ([], [dep_block[name]]) if name in dep_block else ([],)
            check(f"1.{op['name']} spend reveals no spender vk: no pool-owner "
                  f"occurrence anywhere; corpus presence only via {name}'s own "
                  "transparent deposit (by-design row above) or nowhere",
                  not pool_occ and trans_occ in allowed,
                  detail=(f"{name}'s vk at POOL-OWNER keys {pool_occ} "
                          f"(MUST be empty), transparent blocks {trans_occ} "
                          f"(allowed only == own deposit block)"
                          if occ else ""))

    # ---- 2. nullifier independence ----------------------------------------
    tokens = sorted(set(HEX64.findall(corpus_text.lower())))[:300]

    def nf_of(name, note):
        delivery = nd.DeliveryWallet.from_runtime(parties[name])
        return pool_model.keyed_nullifier(delivery.nullifier_key, scope,
                                          bytes.fromhex(note["commit_hex"]),
                                          note["pool_position"]).hex()

    def nf_spend_height(op_name):
        return op_tx[op_name][0]

    bob6 = next(n for n in notes_by_party["bob"] if n["amount"] == 6)
    nf_bob = nf_of("bob", bob6)
    spend_h = nf_spend_height("bob-carol")
    nf_blocks = sorted(h for h, text in corpus["blocks"].items()
                       if nf_bob in text.lower())
    nf_stream = sorted(r["height"] for r in corpus["stream_records"]
                       if nf_bob in json.dumps(r).lower())
    check("2.bob's spent nullifier appears in EXACTLY ONE block (its own "
          "spend tx, where prev_txid and the journal nullifier slot mirror "
          "the same value) and in exactly one stream record",
          nf_blocks == [spend_h] and nf_stream == [spend_h],
          detail=f"blocks:{nf_blocks} stream:{nf_stream} spend block {spend_h}",
          verdict_ok="PUBLIC (its own spend only)", verdict_bad="LEAK")
    earlier = [h for h, text in corpus["blocks"].items()
               if h < spend_h and nf_bob in text.lower()]
    earlier_stream = [r["height"] for r in corpus["stream_records"]
                      if r["height"] < spend_h
                      and nf_bob in json.dumps(r).lower()]
    check("2.the nullifier appears in NO earlier block or stream record",
          not earlier and not earlier_stream, detail=f"{earlier}{earlier_stream}")

    # no nullifier is an nk-free function of published data (structural sanity)
    images = {hashlib.blake2b(bytes.fromhex(t), digest_size=32).hexdigest()
              for t in tokens}
    for t1 in tokens:
        for t2 in tokens:
            if t1 <= t2:
                images.add(hashlib.blake2b(bytes.fromhex(t1 + t2),
                                           digest_size=32).hexdigest())
    bad = []
    for op_name, note in state["spent"].items():
        name = {"alice-bob": "alice", "bob-carol": "bob",
                "carol-exit": "carol", "dave-erin": "dave"}[op_name]
        nf = nf_of(name, note)
        if nf in images:
            bad.append(op_name + " (blake2b of published word/pair)")
        pre = pm.digest(b"spend-tag", pm.word(scope),
                        pm.word(bytes.fromhex(note["commit_hex"])),
                        pm.u64(note["pool_position"]))
        if hashlib.blake2b(pre, digest_size=32).hexdigest() == nf:
            bad.append(op_name + " (unkeyed spend-tag)")
        if (hashlib.blake2b(b"vice-nullifier" + bytes.fromhex(note["rho_hex"])
                            + bytes.fromhex(note["commit_hex"]),
                            digest_size=32).hexdigest() == nf):
            bad.append(op_name + " (tier-2 nullifier formula)")
    check("2.NO nullifier is blake2b(any published word, any published pair, "
          "the unkeyed spend-tag preimage or the Tier-2 formula) — without nk "
          "the spend->note link is not computable (structural sanity)",
          not bad, detail=str(bad),
          verdict_ok="KEYED ONLY (nk required)")
    bob_delivery = nd.DeliveryWallet.from_runtime(parties["bob"])
    check("2.positive control: the nullifier is recomputable exactly by the "
          "owner: keyed_nullifier(nk, scope, commit, position)",
          nf_bob == pool_model.keyed_nullifier(bob_delivery.nullifier_key,
                                               scope,
                                               bytes.fromhex(bob6["commit_hex"]),
                                               bob6["pool_position"]).hex(),
          verdict_ok="OWNER-COMPUTABLE ONLY")

    # ---- 3. visible-channel exactness + recipient anonymity ---------------
    got = {}
    for op in ops:
        _h, tx = op_tx[op["name"]]
        f = op["fields"]
        vis = [o["amount"] for o in tx["outputs"] if not o.get("pool_out")]
        if f["kind"] == 2:
            vis.append(f["deposit_total"])
        if f["kind"] == 1:
            vis.append(f["exit_amount"])
        got[op["name"]] = sorted(a for a in vis if a)
    chan_ok = True
    for op in ops:
        f, g = op["fields"], got[op["name"]]
        if f["kind"] == 0:
            okk = g == []           # transfer: no visible amount anywhere
        elif f["kind"] == 1:
            okk = g == [f["exit_amount"]] * 2   # dest out mirrors the journal
        else:
            okk = (f["deposit_total"] in g and all(a > 0 for a in g)
                   and f["deposit_total"] in (10, 6))
        chan_ok = chan_ok and okk
    check("3.visible amount channels are EXACTLY {deposit transparent totals "
          "(10, 6: journal deposit_total + change output), exit transparent "
          "amount (4: dest out mirroring the journal exit_amount), fees=0}: "
          "the three transfers expose no amount at all", chan_ok,
          detail=f"visible amounts per op: {got}",
          verdict_ok="CHANNELS = EXPECTED", verdict_bad="LEAK")
    for name in ("bob", "erin"):
        vk_bad = bool(vk_report[name])
        commit_bad = commit_of(parties[name]) in corpus_text
        check(f"3.recipient {name} is identified by NOTHING in the corpus "
              "(no vk anywhere, no transparent commit, no journal field)",
              not vk_bad and not commit_bad,
              detail=f"vk occurrences {vk_report[name]}")
    carol_commit = commit_of(parties["carol"])
    blocks_with_carol = sorted(h for h, text in corpus["blocks"].items()
                               if carol_commit in text)
    only_exit = bool(blocks_with_carol) and all(
        h == op_tx["carol-exit"][0] for h in blocks_with_carol)
    check("3.carol's transparent COMMIT appears ONLY at her own exit dest "
          "(by design); before that nothing identifies her as the recipient "
          "of bob's 4 VC", only_exit,
          detail=f"commit in blocks {blocks_with_carol}, exit block "
                 f"{op_tx['carol-exit'][0]}; carol's vk placement is graded "
                 "on the spender-vk rows",
          verdict_ok="LINKED-BY-DESIGN (own exit dest only)")
    t = state["times"]
    info("3.caveat (reviewer)",
         "pairings an observer CAN make: dave deposits 6 and moves pool value "
         f"{t['dave_send'] - t['dave_deposit']:.1f}s later — his transfer "
         "amount is guessable as ~= his visible deposit total; alice->bob and "
         f"dave->erin are STRUCTURALLY IDENTICAL transfers (1 nullifier + 2 "
         "opaque notes, zero visible amounts, fee 0) separated by "
         f"{abs(t['dave_send'] - t['alice_send']):.1f}s — with any aux info "
         "of equal amounts an observer pairs them by amount+timing. The 6 "
         "itself is NOT visible: deposit_total is hidden inside the proof-"
         "checked statement, only Σtransparent in/out is public.")
    check("3.transfer amounts stay invisible: neither transfer's published "
          "record carries 6 or 4 as an amount field",
          got["alice-bob"] == [] and got["dave-erin"] == []
          and got["bob-carol"] == [])
    pool_info_now = http_json(state["url"] + "/api/pool/info", timeout=5)
    info("3.budget channel",
         f"GET /api/pool/info total == {pool_info_now['total']} is public: it "
         "reveals only Σ deposits − Σ exits − fees (10+6−4=12), nothing "
         "per-payment")

    # ---- 4. graph arity ----------------------------------------------------
    FORBIDDEN = re.compile(r"position|pos|index|path|rho|owner|anchor|opening",
                           re.I)
    allowed = {"out_index", "version", "inputs", "outputs", "commit", "amount",
               "note_commit", "pool_out", "prev_txid", "vk", "sig",
               "proof_spend", "payment", "receipt", "pool_payment", "envhash",
               "envelope", "envelope_b64", "height", "block_hash", "created",
               "spent", "deposit_totals", "pool_root", "scope", "root",
               "total", "leaves", "roots", "mempool", "txs"}

    def walk(obj, where):
        offenders = []
        if isinstance(obj, dict):
            for key, val in obj.items():
                if key not in allowed and FORBIDDEN.search(key):
                    offenders.append(f"{where}.{key}")
                offenders += walk(val, f"{where}.{key}")
        elif isinstance(obj, list):
            for i, val in enumerate(obj):
                offenders += walk(val, f"{where}[{i}]")
        return offenders

    offenders = []
    for h, block in corpus["blocks_parsed"].items():
        for ti, tx in enumerate(block["txs"]):
            if (tx.get("pool_payment")
                    or any(i.get("proof_spend") for i in tx["inputs"])
                    or any(o.get("pool_out") for o in tx["outputs"])):
                offenders += walk(tx, f"block{h}.tx{ti}")
    for r in corpus["stream_records"]:
        offenders += walk(r, f"stream{r['height']}")
    check("4.stream + pool tx JSON expose NO per-note position/index/path/"
          "opening field anywhere (parsed-structure walk, not just strings)",
          not offenders, detail=str(offenders[:4]),
          verdict_ok="ARITY CLEAN", verdict_bad="LEAK")

    for op in ops:
        _h, tx = op_tx[op["name"]]
        f = op["fields"]
        proofs = [i for i in tx["inputs"] if i.get("proof_spend")]
        poolouts = [o for o in tx["outputs"] if o.get("pool_out")]
        transparent = [o for o in tx["outputs"] if not o.get("pool_out")]
        if f["kind"] == 2:
            ok = (not proofs and len(poolouts) == 2
                  and f["nullifier"] == "00" * 32 and f["anchor"] == "00" * 32
                  and all(o["amount"] == 0 for o in poolouts)
                  and len(transparent) <= 1
                  and all(o["commit"] == commit_of(parties[op["party"]])
                          for o in transparent))
            shape = ("two opaque output notes + at most one change output to "
                     "the depositor, zero nullifier/anchor")
        else:
            ok = (len(proofs) == 1 and proofs[0]["out_index"] == 0
                  and proofs[0]["prev_txid"] == f["nullifier"]
                  and len(tx["inputs"]) == 1 and f["nullifier"] != "00" * 32)
            if f["kind"] == 0:
                ok = ok and len(poolouts) == 2 and not transparent
                shape = "exactly one nullifier + two opaque outputs"
            else:
                ok = (ok and len(poolouts) == 1 and len(transparent) == 1
                      and transparent[0]["amount"] == f["exit_amount"]
                      and f["out1"] == "00" * 32)
                shape = ("exactly one nullifier + one opaque note "
                         "(out1 zero-padded) + one transparent exit output")
            ok = ok and proofs[0]["out_index"] == 0
        check(f"4.graph arity of {op['name']}: {shape}", ok,
              verdict_ok="ARITY OK",
              detail=f"inputs={len(tx['inputs'])} pool_outs={len(poolouts)} "
                     f"transparent={len(transparent)}")
    check("4.SPEC-v2 reserved bytes are zero in all six journals (fixed shape, "
          "no side-channel space inside the 284-byte journal)",
          all(op["fields"]["reserved"] == (0, 0) for op in ops))

    # ---- 5. recipient-ambiguity for the exit ------------------------------
    carol4 = next(n for n in notes_by_party["carol"] if n["amount"] == 4)
    nf_carol = nf_of("carol", carol4)
    commits = {note["commit"] for r in corpus["stream_records"]
               for note in r["created"]}
    check("5.the exit nullifier is NOT equal to any published leaf commitment "
          "(observer cannot compute it without carol's nk)",
          nf_carol not in commits,
          verdict_ok="AMBIGUOUS (which leaf hidden)")
    exit_h, exit_tx = op_tx["carol-exit"]
    pre_leaves = {note["commit"] for r in corpus["stream_records"]
                  if r["height"] < exit_h for note in r["created"]}
    leaked = [c for c in pre_leaves if c in json.dumps(exit_tx)]
    check("5.the exit tx references NONE of the pool's pre-existing leaves — "
          f"of the {len(pre_leaves)} leaves that existed before the exit, the "
          "record reveals WHICH one was consumed",
          not leaked, detail=str(leaked),
          verdict_ok="AMBIGUOUS (which leaf hidden)")
    created_h = next(r["height"] for r in corpus["stream_records"]
                     for n in r["created"] if n["commit"] == carol4["commit_hex"])
    info("5.exit timing caveat",
         f"carol's note appeared in block {created_h} and exited in block "
         f"{exit_h} — the fresh-note-then-exit sequence is the observer's "
         "best heuristic; no published field confirms it")

    # ---- 6. wallet read traffic -------------------------------------------
    offenders = {name: w for name, (_a, _b, w)
                 in state["scan_windows"].items() if w is not None}
    n_reads = sum(len(GETS[a:b]) for a, b, _ in state["scan_windows"].values())
    check(f"6.all five wallet scans (alice/bob/carol/dave/erin, {n_reads} GETs) "
          "read ONLY /api/pool/info + /api/pool/stream — no URL ever contains "
          "a 64-hex string or a vcp1 address", not offenders,
          detail=str(offenders))


# ========================================================= Tier-2 contrast audit

def audit_tier2_contrast(t2):
    corpus, bob2, note = t2["corpus"], t2["bob2"], t2["note"]
    reveal_tx, reveal_h = None, None
    for h, block in corpus["blocks_parsed"].items():
        for tx in block["txs"]:
            if any(i.get("note_spend") for i in tx["inputs"]):
                reveal_tx, reveal_h = tx, h
    if not reveal_tx:
        fail("tier-2 contrast: reveal tx not found in the corpus")
        return
    ns = next(i["note_spend"] for i in reveal_tx["inputs"]
              if i.get("note_spend"))
    opening = ns.get("opening", ns)

    def as_bytes(v):
        return bytes(v) if isinstance(v, list) else bytes.fromhex(v)

    vk_bytes, rho, r = as_bytes(opening["vk"]), as_bytes(opening["rho"]), \
        as_bytes(opening["r"])
    amount = opening["amount"]
    check("T2.INFO-contrast: the Tier-2 REVEAL publishes the note's vk + the "
          "AMOUNT + rho + r + merkle index + path — the observer learns "
          "everything about the spent note (Tier-3 has no such event)",
          vk_bytes == bob2["vk"] and amount == note["amount"]
          and ("index" in ns or "index" in opening)
          and ("path" in ns or "path" in opening),
          verdict_ok="LEAK (Tier-2 reveal, by design)",
          verdict_bad="HIDDEN?!", detail=f"reveal block {reveal_h}, "
          f"published part amount {amount}")
    commit = hashlib.blake2b(b"vice-note" + vk_bytes
                             + amount.to_bytes(8, "little") + rho + r,
                             digest_size=32).hexdigest()
    earlier = [h for h, text in corpus["blocks"].items()
               if h < reveal_h and commit in text]
    check("T2.INFO-contrast: the opening is LINKABLE — recomputing "
          "blake2b(vice-note||vk||amount||rho||r) from the reveal reproduces "
          "the funding commitment (block(s) %s): Tier-2 pins spend->creation, "
          "Tier-3's keyed nullifier cannot be recomputed this way"
          % earlier,
          bool(earlier) and commit in corpus["corpus"],
          verdict_ok="LEAK (linkable opening, by design)",
          verdict_bad="HIDDEN?!")


# ======================================================================= main

def main():
    assert VICD.is_file() and MINER_EXE.is_file(), "build vicd + cuda miner first"
    procs3, procs2 = [], []
    try:
        state, procs3 = run_tier3()
        audit_tier3(state)
        t2, procs2 = run_tier2_contrast()
        audit_tier2_contrast(t2)
    finally:
        transfers.http_json = _real_http_json
        stop(*procs3, *procs2)
        shutil.rmtree(_tmp, ignore_errors=True)

    if not RESULTS:
        print("AUDIT RESULT: no checks ran")
        sys.exit(2)
    print("\n================= TIER-3 POOL PRIVACY AUDIT ================",
          flush=True)
    width = max(len(p) for p, _ in RESULTS)
    print(f"{'property'.ljust(width)} | verdict")
    print("-" * (width + 40))
    for prop, verdict in RESULTS:
        print(f"{prop.ljust(width)} | {verdict}")
    print("-" * (width + 40))
    extra = [
        ("spend->note link: keyed nullifier needs nk, opens nothing", "HIDDEN"),
        ("transfer amounts/recipients: behind vcp1 envelopes (ML-KEM+AES-GCM)",
         "HIDDEN"),
        ("deposits/exits: transparent totals + exit dest commit by design",
         "LINKED-BY-DESIGN"),
        ("pool budget total: only Σ deposits − Σ exits − fees is public",
         "LINKED-BY-DESIGN"),
        ("equal-amount transfers pairable by amount+timing correlation",
         "MITIGATED (caveat)"),
        ("Tier-2 reveal event (vk+amount+linkable opening): REMOVED in Tier-3",
         "HIDDEN (no reveal)"),
        ("spender vk on pool spends: owner declaration signed by a per-spend "
         "EPHEMERAL key — spends carry no wallet key",
         "HIDDEN (ephemeral vk)"),
        ("node operator sees each scanner's IP + poll times", "LEAK (operator)"),
    ]
    for prop, verdict in extra:
        print(f"{prop.ljust(width)} | {verdict}")
    print("=============================================================",
          flush=True)
    if FAILURES:
        print(f"AUDIT RESULT: {len(FAILURES)} FAILED CHECK(S): {FAILURES}")
        sys.exit(1)
    print("AUDIT RESULT: ALL ASSERTIONS PASSED — no secret/identity leak found "
          "in the Tier-3 public record; known-by-design channels marked as such.")


if __name__ == "__main__":
    main()
