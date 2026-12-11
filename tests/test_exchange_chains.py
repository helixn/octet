"""Тесты цепочек с мок-сетью (весь I/O — через внедряемые fetch/post).

VC: депозит по индивидуальному адресу из дерева сида, зачисление ровно после
6 подтверждений (сверка с высотой tip), сборка/подпись/отправка вывода через
канонический /api/tx_unsigned. Solana: жёсткая проверка минта/получателя/
memo-тега/commitment, отказ на чужом минте, manual packet и отказ подписи
без env.
"""
import hashlib
import json

import pytest

from exchange.chains import solana_chain
from exchange.chains.solana_chain import (MEMO_PROGRAM, TOKEN_PROGRAM,
                                          SolanaDepositor, SolanaWithdrawalSigner)
from exchange.chains.vc_chain import (VCWithdrawalBroadcaster, VCDepositor,
                                      commit_of_vk, derive_deposit_key, vc_address)
from exchange.engine import ExchangeEngine
from exchange.store import Store

SEED = bytes(range(32))
MINT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
OTHER_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
HOT = "HotWalletAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
DEST_BASE58 = "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM"


def make_engine(tmp_path):
    return ExchangeEngine(Store(tmp_path / "chain.sqlite3"))


# --------------------------------------------------------------------- VC
class FakeNode:
    """Мок RPC Vice City: /api/info, /api/utxos, /api/tx_unsigned, /api/tx."""

    def __init__(self, height=100):
        self.height = height
        self.utxos = {}
        self.broadcasts = []
        self.unsigned = []

    def fetch(self, url, payload=None):
        if url.endswith("/api/info"):
            return {"coin": "Vice City (VC)", "height": self.height, "tip": "aa" * 32}
        if "/api/utxos?commit=" in url:
            return {"utxos": list(self.utxos.get(url.split("commit=")[1], []))}
        if url.endswith("/api/tx_unsigned"):
            self.unsigned.append(payload)
            body = {"version": 1,
                    "inputs": [{"prev_txid": i["prev_txid"], "out_index": i["out_index"],
                                "vk": [], "sig": []} for i in payload["inputs"]],
                    "outputs": payload["outputs"]}
            txid = hashlib.blake2b(json.dumps(payload, sort_keys=True).encode(),
                                   digest_size=32).hexdigest()
            return {"txid": txid, "tx": json.dumps(body)}
        if url.endswith("/api/tx"):
            self.broadcasts.append(payload)
            return {"accepted": hashlib.blake2b(b"posted", digest_size=32).hexdigest()}
        raise AssertionError(f"неизвестный маршрут {url}")


def test_deposit_key_tree_is_deterministic_and_matches_wallet_core(tmp_path):
    from app.vicecity import wallet_core
    vk, sk = derive_deposit_key(SEED, 1)
    assert vc_address(vk) == wallet_core.vc_address(vk)   # та же формула адреса
    assert vc_address(vk).startswith("vc1")
    assert commit_of_vk(vk) == hashlib.blake2b(vk, digest_size=32).hexdigest()
    other_vk, _ = derive_deposit_key(SEED, 2)
    assert other_vk != vk
    again, _ = derive_deposit_key(SEED, 1)
    assert again == vk                                     # детерминированно
    with pytest.raises(ValueError):
        derive_deposit_key(SEED, 0)


def test_vc_deposit_credited_at_six_confirmations(tmp_path):
    engine = make_engine(tmp_path)
    uid = engine.register_user("ee" * 976)
    node = FakeNode(height=100)
    depositor = VCDepositor("http://node", node.fetch, engine, SEED, {"confirmations": 6})
    commit = commit_of_vk(derive_deposit_key(SEED, uid)[0])
    node.utxos[commit] = [{"prev_txid": "ab" * 32, "out_index": 0, "amount": 7}]

    summary = depositor.scan_once()                       # 1 подтверждение
    assert summary == {"tip": 100, "recorded": 1, "credited": 0}
    assert engine.balances(uid)["vc"] == 0
    node.height = 104
    assert depositor.scan_once()["credited"] == 0         # 5 подтверждений
    node.height = 105
    assert depositor.scan_once()["credited"] == 1         # ровно 6
    assert engine.balances(uid)["vc"] == 7
    engine.audit()
    node.height = 110                                     # идемпотентность
    depositor.scan_once()
    assert engine.balances(uid)["vc"] == 7
    assert engine.store.deposits_of(uid)[0]["state"] == "credited"


def test_vc_deposit_reorg_resets_confirmation_clock(tmp_path):
    engine = make_engine(tmp_path)
    uid = engine.register_user("ee" * 976)
    node = FakeNode(height=100)
    depositor = VCDepositor("http://node", node.fetch, engine, SEED, {"confirmations": 6})
    commit = commit_of_vk(derive_deposit_key(SEED, uid)[0])
    node.utxos[commit] = [{"prev_txid": "ab" * 32, "out_index": 0, "amount": 5}]
    depositor.scan_once()
    node.height = 40                                      # история уехала назад
    depositor.scan_once()
    assert engine.balances(uid)["vc"] == 0
    node.height = 45                                      # 45-40+1 == 6
    assert depositor.scan_once()["credited"] == 1


def test_vc_withdrawal_broadcast_signed_and_marked(tmp_path):
    engine = make_engine(tmp_path)
    uid = engine.register_user("ff" * 976)
    node = FakeNode()
    commit = commit_of_vk(derive_deposit_key(SEED, uid)[0])
    node.utxos[commit] = [{"prev_txid": "cd" * 32, "out_index": 0, "amount": 10}]
    engine.credit(uid, "vc", 20)   # депозит зачислен в кастодию движка
    dest = "AB" * 32
    wid = engine.request_withdrawal(uid, "vc", 3, dest)
    broadcaster = VCWithdrawalBroadcaster("http://node", node.fetch, engine, SEED)
    sent = broadcaster.broadcast_once()
    assert len(sent) == 1 and sent[0]["withdrawal_id"] == wid
    row = engine.store.withdrawal(wid)
    assert row["state"] == "sent" and row["tx"] == sent[0]["tx"]
    # сборка: выход на коммит получателя + сдача владельцу
    unsigned = node.unsigned[0]
    assert unsigned["outputs"][0] == {"commit": dest.lower(), "amount": 3}
    assert unsigned["outputs"][1] == {"commit": commit, "amount": 7}
    # подпись: ML-DSA над каноническим txid вклеена во входы
    posted = node.broadcasts[0]
    vk, _ = derive_deposit_key(SEED, uid)
    assert posted["inputs"][0]["vk"] == list(vk)
    assert len(posted["inputs"][0]["sig"]) > 0
    # нехватка UTXO -> error с русской причиной, вывод не уходит
    # (в кастодии 17 VC хватает, но на цепочке на этом адресе только 10)
    wid2 = engine.request_withdrawal(uid, "vc", 15, dest)
    broadcaster.broadcast_once()
    row2 = engine.store.withdrawal(wid2)
    assert row2["state"] == "error" and "доступно" in row2["error"]


# ----------------------------------------------------------------- Solana
def spl_tx(mint=MINT, destination=HOT, amount=1_500_000, memo="vce:1", err=None,
           checked=True):
    if checked:
        parsed = {"type": "transferChecked",
                  "info": {"mint": mint, "source": "SourceTA", "destination": destination,
                           "authority": "Auth", "tokenAmount": {"amount": str(amount),
                                                                "decimals": 6}}}
    else:
        parsed = {"type": "transfer",
                  "info": {"source": "SourceTA", "destination": destination,
                           "authority": "Auth", "amount": str(amount)}}
    transaction = {"transaction": {"message": {"instructions": [
        {"program": "spl-token", "programId": TOKEN_PROGRAM, "parsed": parsed}]}},
        "meta": {"err": err, "innerInstructions": []},
        "confirmationStatus": ["confirmed"]}
    if memo is not None:
        transaction["meta"]["innerInstructions"] = [{
            "index": 0, "instructions": [
                {"program": "spl-memo", "programId": MEMO_PROGRAM,
                 "parsed": {"type": "memo", "info": {"memo": memo}}}]}]
    return transaction


class FakeSolanaRpc:
    def __init__(self):
        self.txs = {}       # signature -> (confirmationStatus, tx|None)
        self.source_mint = MINT
        self.errors = []

    def post(self, url, payload, timeout=15):
        method, params = payload["method"], payload["params"]
        response = {"jsonrpc": "2.0", "id": payload["id"], "result": None}
        if method == "getSignaturesForAddress":
            # настоящий RPC отдаёт свежие подписи первыми
            response["result"] = [{"signature": s, "confirmationStatus": status}
                                  for s, (status, _tx) in reversed(list(self.txs.items()))]
        elif method == "getTransaction":
            status, tx = self.txs.get(params[0], (None, None))
            response["result"] = tx if status else None
        elif method == "getAccountInfo":
            response["result"] = {"data": {"parsed": {"info": {"mint": self.source_mint}}}}
        else:
            self.errors.append(method)
            response["error"] = {"message": f"метод {method} не настроен"}
        return response


def make_solana(tmp_path, users=2, **config_overrides):
    engine = make_engine(tmp_path)
    uids = [engine.register_user(vk * 976) for vk in "ab"[:users]]
    config = {"hot_wallet_pubkey": HOT, "usdt_mint": MINT, "memo_prefix": "vce:",
              "min_deposit_usdt": "1", "fee_wallet": "FeeWalletAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}
    config.update(config_overrides)
    rpc = FakeSolanaRpc()
    depositor = SolanaDepositor("http://rpc", rpc.post, engine, config)
    return engine, uids, depositor, rpc


def test_solana_memo_credit_strict_checks(tmp_path):
    engine, uids, depositor, rpc = make_solana(tmp_path)
    assert uids[0] == 1 and uids[1] == 2
    rpc.txs["sig-foreign-mint"] = (["confirmed"], spl_tx(mint=OTHER_MINT))
    rpc.txs["sig-foreign-dest"] = (["confirmed"], spl_tx(destination="OtherWallet"))
    rpc.txs["sig-no-memo"] = (["confirmed"], spl_tx(memo=None))
    rpc.txs["sig-unknown-memo"] = (["confirmed"], spl_tx(memo="vce:ff"))
    rpc.txs["sig-err"] = (["confirmed"], spl_tx(err={"ProgramFailed": "x"}))
    rpc.txs["sig-unconfirmed"] = (["processed"], spl_tx())
    rpc.txs["sig-small"] = (["confirmed"], spl_tx(amount=999_999))
    summary = depositor.scan_once()
    assert summary["credited"] == 0 and summary["rejected"] == 6
    assert engine.balances(uids[0])["usdt"] == 0
    states = {sig: engine.store.solana_seen(sig) for sig in rpc.txs}
    assert "минт" in states["sig-foreign-mint"]
    assert "горячий" in states["sig-foreign-dest"]
    assert "memo" in states["sig-no-memo"] and "не принадлежит" in states["sig-unknown-memo"]
    assert "ошибкой" in states["sig-err"] and "минимальной" in states["sig-small"]
    assert engine.store.solana_seen("sig-unconfirmed") is None  # ждём confirmed

    # чистый перевод: 1.5 USDT -> 1.5e10 ledger-единиц пользователю vce:2
    rpc.txs["sig-good"] = (["confirmed"], spl_tx(amount=1_500_000, memo="vce:2"))
    assert depositor.scan_once()["credited"] == 1
    assert engine.balances(uids[1])["usdt"] == 1_500_000 * 10**4
    assert engine.balances(uids[0])["usdt"] == 0
    deposits = engine.store.deposits_of(uids[1])
    assert deposits[0]["state"] == "credited"
    assert deposits[0]["payload"].find("fee_wallet") >= 0   # учётный адрес в журнале
    engine.audit()
    before = engine.balances(uids[1])["usdt"]
    assert depositor.scan_once()["checked"] == 0            # курсор: без double-credit
    assert engine.balances(uids[1])["usdt"] == before


def test_solana_raw_transfer_resolves_mint_strictly(tmp_path):
    engine, uids, depositor, rpc = make_solana(tmp_path)
    rpc.txs["sig-raw"] = (["finalized"], spl_tx(checked=False))
    assert depositor.scan_once()["credited"] == 1
    assert engine.balances(uids[0])["usdt"] == 1_500_000 * 10**4
    # а на чужом минте источника — отказ даже для «сырого» перевода
    rpc.source_mint = OTHER_MINT
    rpc.txs["sig-raw-bad"] = (["confirmed"], spl_tx(checked=False))
    assert depositor.scan_once()["rejected"] == 1


def test_solana_withdrawal_manual_packet_and_sign_refusals(tmp_path, monkeypatch):
    monkeypatch.delenv("VC_EXCHANGE_ALLOW_SIGN", raising=False)
    withdrawal = {"id": 1, "uid": 1, "asset": "usdt", "dest": DEST_BASE58,
                  "amount": 12345 * 10**4}
    quiet = SolanaWithdrawalSigner("http://rpc", None, {"usdt_mint": MINT})
    prepared = quiet.prepare(withdrawal)
    assert prepared["mode"] == "manual"
    packet = prepared["packet"]
    assert packet["recipient"] == DEST_BASE58
    assert packet["amount"] == 12345 and packet["decimals"] == 6 and packet["mint"] == MINT

    # allow_sign, но нет env: подпись запрещена
    enabled = SolanaWithdrawalSigner("http://rpc", None,
                                     {"usdt_mint": MINT, "allow_sign": True})
    with pytest.raises(ValueError, match="VC_EXCHANGE_ALLOW_SIGN"):
        enabled.prepare(withdrawal)
    monkeypatch.setenv("VC_EXCHANGE_ALLOW_SIGN", "1")
    if not solana_chain.HAVE_SOLDERS:
        # env есть, solders нет — отказ с pip-подсказкой
        with pytest.raises(ValueError, match="solders"):
            enabled.prepare(withdrawal)
