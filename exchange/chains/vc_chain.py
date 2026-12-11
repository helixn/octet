"""Пополнение и вывод VC через RPC Vice City ноды.

Депозитные адреса пользователей выводятся детерминированно из серверного
сида: sk_seed = BLAKE2b-256(b"VC/exchange-deposit" || seed || u64_be(uid))
-> ML-DSA-65 key_derive; адрес — тот же ``vc1``-алгоритм, что и в
``app/vicecity/wallet_core.vc_address`` (Bech32m(BLAKE2b-256(vk))), а
владельческий коммит UTXO — BLAKE2b-256(vk), как в ``transfers.py``.

ВАЖНО (модель кастодии): сервер/подписчик хранит сид, то есть знает ВСЕ
приватные ключи депозитных адресов — это осознанный «горячий» контур,
документированный в docs/exchange.md.

Маршруты ноды (node/vice-node/src/node.rs): GET /api/info {height, tip, ...},
GET /api/utxos?commit= -> {utxos:[{prev_txid,out_index,amount}]},
POST /api/tx_unsigned {inputs,outputs} -> {txid, tx} (канонический txid
считает нода), POST /api/tx <подписанный tx> -> {accepted: txid}.

Зачисление депозита: UTXO замечен впервые -> deposit state «watching» с
высотой first_seen; при tip.height - first_seen + 1 >= confirmations (6) —
credit. Сетевого fee-поля у прозрачной VC-транзакции нет (комиссия майнится
через /api/minejob), поэтому vc-резерв вывода по умолчанию 0.

Весь сетевой ввод-вывод — через внедряемый fetch(url, payload)->dict.
"""
import hashlib
import json
import urllib.request

from dilithium_py.ml_dsa import ML_DSA_65

DEPOSIT_DOMAIN = b"VC/exchange-deposit"

# --- Bech32m (BIP-350), копияderive'а из app/vicecity/wallet_core.py --------
# Импортировать wallet_core напрямую «нечисто»: он тянет mnemonic и в момент
# импорта подменяет ML_DSA_65.random_bytes. Формула адреса обязана совпадать
# байт-в-байт: vc1 = Bech32m(HRP="vc", BLAKE2b-256(vk)).
HRP = "vc"
CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
BECH32M_CONST = 0x2BC830A3999204F1


def _polymod(values):
    gen = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
    chk = 1
    for v in values:
        b = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ v
        for i in range(5):
            chk ^= gen[i] if ((b >> i) & 1) else 0
    return chk


def _hrp_expand(hrp):
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def _checksum(hrp, data):
    values = _hrp_expand(hrp) + data
    mod = _polymod(values + [0] * 6) ^ BECH32M_CONST
    return [(mod >> 5 * (5 - i)) & 31 for i in range(6)]


def _convertbits(data, frombits, tobits, pad=True):
    acc = bits = 0
    ret = []
    maxv = (1 << tobits) - 1
    for value in data:
        acc = (acc << frombits) | value
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if pad and bits:
        ret.append((acc << (tobits - bits)) & maxv)
    return ret


def vc_address(vk: bytes) -> str:
    """vc1… = Bech32m(BLAKE2b-256(ML-DSA vk)) — идентично wallet_core."""
    digest = hashlib.blake2b(vk, digest_size=32).digest()
    data = _convertbits(digest, 8, 5)
    return HRP + "1" + "".join(CHARSET[d] for d in data + _checksum(HRP, data))


def commit_of_vk(vk: bytes) -> str:
    """Коммит владельца UTXO — BLAKE2b-256(vk), как owner в transfers.py."""
    return hashlib.blake2b(vk, digest_size=32).hexdigest()


def derive_deposit_key(seed: bytes, uid: int) -> tuple[bytes, bytes]:
    """Детерминированная ML-DSA-65 пара депозитного адреса пользователя."""
    if len(seed) != 32:
        raise ValueError("Сид биржи должен занимать ровно 32 байта.")
    if type(uid) is not int or uid < 1:
        raise ValueError("Идентификатор пользователя должен быть целым больше нуля.")
    xi = hashlib.blake2b(DEPOSIT_DOMAIN + seed + uid.to_bytes(8, "big"),
                        digest_size=32).digest()
    return ML_DSA_65.key_derive(xi)


def http_fetch(url, payload=None, timeout=15):
    """Реализация fetch по умолчанию: GET (payload=None) или JSON POST."""
    if payload is None:
        request = urllib.request.Request(url, method="GET")
    else:
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class VCDepositor:
    """Опрос /api/utxos по депозитным коммитам; зачисление после N подтверждений."""

    def __init__(self, node_rpc, fetch, engine, seed, config=None):
        self.node_rpc = node_rpc.rstrip("/")
        self.fetch = fetch
        self.engine = engine
        self.seed = seed
        config = config or {}
        self.confirmations = int(config.get("confirmations", 6))

    def scan_once(self):
        info = self.fetch(f"{self.node_rpc}/api/info", None)
        tip = int(info["height"])
        store = self.engine.store
        recorded = credited = 0
        for uid in store.all_uids():
            vk, _ = derive_deposit_key(self.seed, uid)
            commit = commit_of_vk(vk)
            utxos = self.fetch(f"{self.node_rpc}/api/utxos?commit={commit}", None)["utxos"]
            for utxo in utxos:
                ref = f"vc:{utxo['prev_txid']}:{utxo['out_index']}"
                if store.has_deposit(ref):
                    continue
                store.add_deposit(uid, "vc", int(utxo["amount"]), ref, "watching", tip,
                                  {"commit": commit})
                recorded += 1
        for deposit in store.uncredited_deposits("vc"):
            first_seen = deposit["first_seen_height"]
            if tip < first_seen:          # перестройка истории: ждём заново
                store.requeue_deposit(deposit["ref"], tip)
                continue
            if tip - first_seen + 1 >= self.confirmations:
                self.engine.credit(deposit["uid"], "vc", deposit["amount"],
                                   kind="deposit", ref=deposit["ref"],
                                   payload={"height_seen": first_seen, "tip": tip})
                store.set_deposit_state(deposit["ref"], "credited")
                credited += 1
        return {"tip": tip, "recorded": recorded, "credited": credited}


def build_and_send_vc_withdrawal(node_rpc, fetch, seed, withdrawal):
    """Собрать, подписать и отправить VC-транзакцию вывода; вернуть txid.

    Вход — со «своего» депозитного адреса uid, выход — на коммит получателя
    (64 hex — «код получателя» прозрачных переводов). Подпись: ML-DSA над
    каноническим txid, который посчитала нода (как wallet transfers.py).
    """
    uid = withdrawal["uid"]
    amount = int(withdrawal["amount"])
    dest = withdrawal["dest"].lower()
    node_rpc = node_rpc.rstrip("/")
    vk, sk = derive_deposit_key(seed, uid)
    owner = commit_of_vk(vk)
    coins = fetch(f"{node_rpc}/api/utxos?commit={owner}", None)["utxos"]
    total = 0
    inputs = []
    for coin in sorted(coins, key=lambda u: u["amount"], reverse=True)[:50]:
        inputs.append({"prev_txid": coin["prev_txid"], "out_index": coin["out_index"]})
        total += coin["amount"]
        if total >= amount:
            break
    if total < amount:
        raise ValueError(f"На депозитном адресе доступно {total} VC, запрошено {amount} VC.")
    outputs = [{"commit": dest, "amount": amount}]
    if total > amount:
        outputs.append({"commit": owner, "amount": total - amount})
    built = fetch(f"{node_rpc}/api/tx_unsigned", {"inputs": inputs, "outputs": outputs})
    if "txid" not in built:
        raise ValueError(f"Нода отказала в сборке транзакции: {built.get('error', built)}")
    tx = json.loads(built["tx"])
    signature = ML_DSA_65.sign(sk, bytes.fromhex(built["txid"]))
    for entry in tx["inputs"]:
        entry["vk"] = list(vk)
        entry["sig"] = list(signature)
    accepted = fetch(f"{node_rpc}/api/tx", tx)
    if "accepted" not in accepted:
        raise ValueError(f"Нода отвергла транзакцию вывода: {accepted.get('error', accepted)}")
    return accepted["accepted"]


class VCWithdrawalBroadcaster:
    """queued VC-выводы -> сборка/подпись/отправка -> mark-sent через движок."""

    def __init__(self, node_rpc, fetch, engine, seed):
        self.node_rpc = node_rpc
        self.fetch = fetch
        self.engine = engine
        self.seed = seed

    def broadcast_once(self):
        sent = []
        for withdrawal in self.engine.store.withdrawals_by_state("vc", "queued"):
            try:
                txid = build_and_send_vc_withdrawal(self.node_rpc, self.fetch, self.seed,
                                                    withdrawal)
            except (ValueError, OSError) as error:
                self.engine.mark_withdrawal_error(withdrawal["id"], error)
                continue
            self.engine.mark_withdrawal_sent(withdrawal["id"], txid)
            sent.append({"withdrawal_id": withdrawal["id"], "tx": txid})
        return sent
