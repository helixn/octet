"""Live private-cycle test: wait for mined funds, shield, mine, unshield,
mine, verify transparent balance and nullifier burn. Run against a live
vicd + gpu_miner on 9332 (from repo root)."""
import sys, json, hashlib, secrets, time
sys.path.insert(0, "C:/Users/wwwal/Documents/octet-hq/octet/app/vicecity")
NODE = "http://127.0.0.1:9332"
import urllib.error
from gpu_miner import http_json

def http_json_dbg(url, payload=None, timeout=10):
    try:
        return http_json(url, payload, timeout)
    except urllib.error.HTTPError as e:
        print("HTTP", e.code, "BODY:", e.read().decode()[:200])
        raise
import wallet_core
w = json.loads(open("C:/Users/wwwal/AppData/Roaming/ViceCity/wallet.json", encoding="utf-8").read())
vk_hex = w["vk_hex"]; sk_bytes = bytes.fromhex(w["sk_hex"])
commit = hashlib.blake2b(bytes.fromhex(vk_hex), digest_size=32).hexdigest()
from dilithium_py.ml_dsa import ML_DSA_65

# wait until wallet has transparent funds
for _ in range(60):
    info = http_json(NODE + "/api/info")
    utxos = http_json(NODE + f"/api/utxos?commit={commit}")["utxos"]
    total = sum(u["amount"] for u in utxos)
    if total >= 5:
        break
    time.sleep(5)
print("height:", info["height"], "| transparent:", total, "VC")

# wait until the previous run's mempool is mined out
for _ in range(30):
    if http_json(NODE + "/api/info")["mempool"] == 0:
        break
    time.sleep(5)
# any previously-pending note is now burned
for n in wallet_core.load_notes():
    nf = hashlib.blake2b(b"vice-nullifier" + bytes.fromhex(n["rho_hex"]) +
                         bytes.fromhex(n["commit_hex"]),
                         digest_size=32).hexdigest()
    if http_json(NODE + f"/api/nullifier_spent?nf={nf}")["spent"]:
        wallet_core.mark_note_spent(n["commit_hex"])
print("mempool clear, notes reconciled")

# 1) SHIELD — fresh utxos right before building (chain moves live)
amount = 5
utxos = http_json(NODE + f"/api/utxos?commit={commit}")["utxos"]
total = sum(u["amount"] for u in utxos)
print("shielding from", len(utxos), "utxos,", total, "VC")
rho, r = secrets.token_bytes(32), secrets.token_bytes(32)
note_commit = hashlib.blake2b(b"vice-note" + bytes.fromhex(vk_hex)
                              + amount.to_bytes(8, "little") + rho + r,
                              digest_size=32).hexdigest()
# largest-first, capped at 50 inputs (block-size admission)
sel = sorted(utxos, key=lambda u: -u["amount"])
picked, acc = [], 0
for u in sel:
    if acc >= amount or len(picked) >= 50:
        break
    picked.append(u); acc += u["amount"]
inputs = [{"prev_txid": u["prev_txid"], "out_index": u["out_index"]} for u in picked]
outputs = [{"commit": commit, "amount": amount, "note_commit": note_commit}]
if acc - amount > 0:
    outputs.append({"commit": commit, "amount": acc - amount})
built = http_json_dbg(NODE + "/api/tx_unsigned", {"inputs": inputs, "outputs": outputs})
tx = json.loads(built["tx"])
sig = ML_DSA_65.sign(sk_bytes, bytes.fromhex(built["txid"]))
for inp in tx["inputs"]:
    inp["vk"] = list(bytes.fromhex(vk_hex)); inp["sig"] = list(sig)
res = http_json_dbg(NODE + "/api/tx", tx)
print("shield accepted:", "accepted" in res)
wallet_core.add_note(note_commit, vk_hex, amount, rho.hex(), r.hex())

# mine the shield tx into a block
time.sleep(25)
print("height after shield mining:", http_json(NODE + "/api/info")["height"])

# 2) UNSHIELD — first unspent note that is actually mined into the tree
n = None
pinfo = None
for cand in wallet_core.unspent_notes():
    try:
        pinfo = http_json(NODE + f"/api/note_path?commit={cand['commit_hex']}")
        n = cand
        break
    except Exception:
        continue  # never mined (chain restarted) — skip
if n is None:
    print("no mined unspent notes — rerun shield")
    raise SystemExit(0)
print("note path index:", pinfo["index"])
nf_hex = hashlib.blake2b(b"vice-nullifier" +
                         bytes.fromhex(n["rho_hex"]) +
                         bytes.fromhex(n["commit_hex"]), digest_size=32).hexdigest()
built = http_json_dbg(NODE + "/api/tx_unsigned", {
    "inputs": [{"prev_txid": nf_hex, "out_index": 0, "note_spend": {
        "vk": n["vk_hex"], "amount": n["amount"],
        "rho": n["rho_hex"], "r": n["r_hex"],
        "index": pinfo["index"], "path": pinfo["path"]}}],
    "outputs": [{"commit": commit, "amount": n["amount"]}]})
tx = json.loads(built["tx"])
sig = ML_DSA_65.sign(sk_bytes, bytes.fromhex(built["txid"]))
tx["inputs"][0]["vk"] = list(bytes.fromhex(n["vk_hex"]))
tx["inputs"][0]["sig"] = list(sig)
res = http_json_dbg(NODE + "/api/tx", tx)
print("unshield accepted:", "accepted" in res)
wallet_core.mark_note_spent(n["commit_hex"])  # burn happens at block
for _ in range(30):  # ждем блок с раскрытием
    spent = http_json(NODE + f"/api/nullifier_spent?nf={nf_hex}")
    if spent["spent"]:
        break
    time.sleep(5)
bal = http_json(NODE + f"/api/balance?commit={commit}")
print("transparent balance:", bal["balance"], "VC | nullifier spent:",
      spent["spent"])
assert bal["balance"] >= 5 and spent["spent"]
print("PRIVATE CYCLE: PASS (shield -> mine -> unshield -> transparent)")
