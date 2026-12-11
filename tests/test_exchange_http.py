"""Интеграционные тесты HTTP-сервера биржи: ThreadingHTTPServer на 127.0.0.1.

Полный ML-DSA-65 вход (challenge/response), два пользователя, встречная
сделка, точная инвариантность Σпользователи + fee + reserve == пополнения,
очередь вывода с списанием, SSE-поток, авторазделение admin/signer-токенов
и отвержение replay одноразового nonce.
"""
import json
import socket
import urllib.error
import urllib.request

import pytest
from decimal import Decimal
from dilithium_py.ml_dsa import ML_DSA_65

from exchange.engine import ExchangeEngine, Settlement, quote_units, usdt
from exchange.server import ExchangeApp, ExchangeServer
from exchange.store import FEE_ACCOUNT, RESERVE_ACCOUNT, Store

ADMIN_TOKEN = "admin-tok"
SIGNER_TOKEN = "signer-tok"


@pytest.fixture
def exchange(tmp_path, monkeypatch):
    monkeypatch.setenv("VC_EXCHANGE_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("VC_EXCHANGE_SIGNER_TOKEN", SIGNER_TOKEN)
    engine = ExchangeEngine(Store(tmp_path / "exchange.sqlite3"))
    app = ExchangeApp(engine)
    server = ExchangeServer(app, "127.0.0.1", 0)
    server.serve_in_thread()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield base, engine, app
    app.stop_event.set()
    server.shutdown()
    server.server_close()


def http(base, method, path, body=None, token=None):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Auth-Token"] = token
    request = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail)
        except json.JSONDecodeError:
            pass
        return error.code, detail


def login(base, wallet):
    vk, sk = wallet
    status, issued = http(base, "POST", "/auth/challenge", {"vk": vk.hex()})
    assert status == 200, issued
    signature = ML_DSA_65.sign(sk, bytes.fromhex(issued["challenge"]))
    status, session = http(base, "POST", "/auth/login",
                           {"vk": vk.hex(), "challenge": issued["challenge"],
                            "sig": signature.hex()})
    assert status == 200, session
    return session["token"], session["uid"], issued


@pytest.fixture
def wallets():
    return [ML_DSA_65.keygen(), ML_DSA_65.keygen()]


def test_full_login_flow_replay_rejected(exchange, wallets):
    base, engine, _ = exchange
    vk, _sk = wallets[0]
    status, issued = http(base, "POST", "/auth/challenge", {"vk": vk.hex()})
    assert status == 200
    assert len(bytes.fromhex(issued["challenge"])) == 32
    signature = ML_DSA_65.sign(wallets[0][1], bytes.fromhex(issued["challenge"]))
    body = {"vk": vk.hex(), "challenge": issued["challenge"], "sig": signature.hex()}
    status, session = http(base, "POST", "/auth/login", body)
    assert status == 200 and session["uid"] == 1 and session["token"]
    # /me защищён
    status, _ = http(base, "GET", "/me")
    assert status == 401
    status, me = http(base, "GET", "/me", token=session["token"])
    assert status == 200 and me["balances"]["usdt"] == 0
    # replay: повторный login с тем же challenge отвергается (nonce одноразовый)
    status, replayed = http(base, "POST", "/auth/login", body)
    assert status == 401
    assert "заново" in replayed["error"] or "не найден" in replayed["error"]
    # подпись над чужим сообщением — отказ
    status, issued2 = http(base, "POST", "/auth/challenge", {"vk": vk.hex()})
    bad = ML_DSA_65.sign(wallets[0][1], b"wrong-nonce-entirely")
    status, error = http(base, "POST", "/auth/login",
                         {"vk": vk.hex(), "challenge": issued2["challenge"], "sig": bad.hex()})
    assert status == 401 and "ML-DSA" in error["error"]


def test_trade_between_two_users_conserves_everything(exchange, wallets):
    base, engine, _ = exchange
    token_a, uid_a, _ = login(base, wallets[0])
    token_b, uid_b, _ = login(base, wallets[1])
    engine.credit(uid_a, "vc", 10)
    engine.credit(uid_b, "usdt", 20 * 10**10)

    status, sell = http(base, "POST", "/order", {"side": "sell", "price": "2", "size": 5},
                        token=token_a)
    assert status == 200 and sell["remaining"] == 5 and sell["order_id"]
    status, book = http(base, "GET", "/book", token=token_b)
    assert status == 200 and book["asks"] == [["2", 5]]
    revision_after_sell = book["revision"]

    status, buy = http(base, "POST", "/order", {"side": "buy", "price": "2", "size": 5},
                       token=token_b)
    assert status == 200 and buy["filled"] == 5 and buy["remaining"] == 0
    settled = Settlement(quote_units(Decimal("2"), 5))
    assert buy["settled"] == {"gross_micro": settled.gross_micro,
                              "creator_units": settled.creator_units,
                              "seller_units": settled.seller_units,
                              "buyer_units": settled.buyer_units}

    balances_a, balances_b = engine.balances(uid_a), engine.balances(uid_b)
    system = engine.system_accounts()
    assert balances_a["vc"] == 5                      # продал 5 из 10
    assert balances_a["usdt"] == settled.seller_units  # продавец получил без комиссии
    assert balances_b["usdt"] == 20 * 10**10 - settled.buyer_units
    # комиссии (fee_units) накапливаются именно на системном reserve
    assert system[RESERVE_ACCOUNT]["usdt"] == settled.creator_units
    # инвариант сохранения: пользователи + fee + reserve == пополнение
    total_usdt = (balances_a["usdt"] + balances_b["usdt"] + system[FEE_ACCOUNT]["usdt"]
                  + system[RESERVE_ACCOUNT]["usdt"])
    assert total_usdt == 20 * 10**10
    # /me: бронь и открытые заявки
    status, me = http(base, "GET", "/me", token=token_b)
    assert status == 200 and me["reserved"] == {"vc": 0, "usdt": 0, "usdt_human": "0"}
    status, book = http(base, "GET", "/book", token=token_b)
    assert book["bids"] == book["asks"] == [] and book["revision"] > revision_after_sell
    engine.audit()


def test_order_errors_and_cancel_frees_reservation(exchange, wallets):
    base, engine, _ = exchange
    token, uid, _ = login(base, wallets[0])
    engine.credit(uid, "usdt", 10 * 10**10)
    status, error = http(base, "POST", "/order", {"side": "buy", "price": "2", "size": 999},
                         token=token)
    assert status == 400 and "USDT" in error["error"]
    status, error = http(base, "POST", "/order", {"side": "buy", "price": "0.5", "size": 1},
                         token=token)
    assert status == 400
    status, order = http(base, "POST", "/order", {"side": "buy", "price": "2", "size": 2},
                         token=token)
    assert status == 200
    status, me = http(base, "GET", "/me", token=token)
    assert me["reserved"]["usdt"] == Settlement(quote_units(Decimal("2"), 2)).buyer_units
    assert len(me["open_orders"]) == 1
    status, cancelled = http(base, "DELETE", "/order", {"id": order["order_id"]}, token=token)
    assert status == 200
    status, me = http(base, "GET", "/me", token=token)
    assert me["reserved"] == {"vc": 0, "usdt": 0, "usdt_human": "0"} and me["open_orders"] == []
    status, error = http(base, "DELETE", "/order", {"id": order["order_id"]}, token=token)
    assert status == 400 and "не найдена" in error["error"]


def test_withdrawal_queue_deducts_at_request(exchange, wallets):
    base, engine, _ = exchange
    token, uid, _ = login(base, wallets[0])
    engine.credit(uid, "usdt", 10 * 10**10)
    status, row = http(base, "POST", "/withdraw",
                       {"asset": "usdt", "amount": "1.5", "dest": "1" * 32}, token=token)
    assert status == 200 and row["state"] == "queued" and row["asset"] == "usdt"
    assert engine.balances(uid)["usdt"] == 10 * 10**10 - int(Decimal("1.5").scaleb(10))
    status, listing = http(base, "GET", "/withdrawals", token=token)
    assert status == 200 and len(listing["withdrawals"]) == 1
    assert listing["withdrawals"][0]["amount"] == int(Decimal("1.5").scaleb(10))
    status, error = http(base, "POST", "/withdraw",
                         {"asset": "usdt", "amount": "900", "dest": "1" * 32}, token=token)
    assert status == 400 and "USDT" in error["error"]
    status, error = http(base, "POST", "/withdraw",
                         {"asset": "usdt", "amount": "1", "dest": "плохой"}, token=token)
    assert status == 400 and "адрес" in error["error"]


def test_admin_and_signer_token_separation(exchange, wallets):
    base, engine, _ = exchange
    token, uid, _ = login(base, wallets[0])
    engine.credit(uid, "usdt", 10 * 10**10)
    _, withdrawal = http(base, "POST", "/withdraw",
                         {"asset": "usdt", "amount": "1", "dest": "1" * 32}, token=token)
    wid = withdrawal["id"]

    # без токена / с чужим токеном — доступ закрыт (включая пользовательский токен)
    assert http(base, "POST", f"/admin/withdrawal/{wid}/mark-sent", {"tx": "h"})[0] == 403
    assert http(base, "POST", f"/admin/withdrawal/{wid}/mark-sent", {"tx": "h"},
                token="wrong-token")[0] == 403
    assert http(base, "POST", f"/admin/withdrawal/{wid}/mark-sent", {"tx": "h"},
                token=token)[0] == 403
    # подписчик (отдельный токен) отмечает sent
    status, result = http(base, "POST", f"/admin/withdrawal/{wid}/mark-sent",
                          {"tx": "tx-hash-1"}, token=SIGNER_TOKEN)
    assert status == 200 and result["state"] == "sent"
    assert engine.store.withdrawal(wid)["tx"] == "tx-hash-1"
    # подпись block тоже доступна подписчику и видна пользователю
    _, second = http(base, "POST", "/withdraw", {"asset": "usdt", "amount": "1", "dest": "1" * 32},
                     token=token)
    status, blocked = http(base, "POST", f"/admin/withdrawal/{second['id']}/block",
                           {"reason": "Дневной лимит исчерпан."}, token=SIGNER_TOKEN)
    assert status == 200 and blocked["state"] == "blocked"
    _, listing = http(base, "GET", "/withdrawals", token=token)
    assert listing["withdrawals"][1]["error"] == "Дневной лимит исчерпан."
    # подписчик видит очередь через admin-опрос, но reserve-add — только admin
    status, queue = http(base, "GET", "/admin/withdrawals?state=queued", token=SIGNER_TOKEN)
    assert status == 200
    status, error = http(base, "POST", "/admin/reserve/add",
                         {"asset": "usdt", "amount": "0.5", "note": "тест"}, token=SIGNER_TOKEN)
    assert status == 403
    status, added = http(base, "POST", "/admin/reserve/add",
                         {"asset": "usdt", "amount": "0.5", "note": "тест"}, token=ADMIN_TOKEN)
    assert status == 200 and added["system"][RESERVE_ACCOUNT]["usdt"] == 5 * 10**9
    # healthz открыт и показывает накопленные комиссии
    status, health = http(base, "GET", "/healthz")
    assert status == 200 and health["ok"] and health["reserve"]["usdt"] == 5 * 10**9


def test_sse_stream_emits_book_and_balance_events(exchange, wallets):
    base, engine, app = exchange
    token, uid, _ = login(base, wallets[0])
    token_b, uid_b, _ = login(base, wallets[1])
    engine.credit(uid, "usdt", 10 * 10**10)
    engine.credit(uid_b, "vc", 3)
    port = int(base.rsplit(":", 1)[1])
    connection = socket.create_connection(("127.0.0.1", port), timeout=15)
    try:
        connection.sendall(f"GET /events HTTP/1.1\r\nHost: x\r\n"
                           f"X-Auth-Token: {token}\r\n\r\n".encode("ascii"))
        reader = connection.makefile("rb")
        header = reader.readline().decode("ascii")
        headers = ""
        while True:  # до пустой строки — конец заголовков
            line = reader.readline()
            if line in (b"\r\n", b"\n", b""):
                break
            headers += line.decode("ascii")
        assert "200" in header and "text/event-stream" in headers

        def next_event():
            while True:
                block = b""
                while True:
                    line = reader.readline()
                    if not line:
                        raise AssertionError("поток закрыт раньше времени")
                    block += line
                    if block.endswith(b"\n\n") or block.endswith(b"\r\n\r\n"):
                        break
                text = block.decode("utf-8").strip()
                if text.startswith(":"):
                    continue  # heartbeat
                for row in text.splitlines():
                    if row.startswith("data:"):
                        return json.loads(row[5:].strip())

        first = next_event()
        assert isinstance(first["book_rev"], int) and isinstance(first["user_rev"], int)
        # событие при изменении книги (чужая заявка личный баланс не тронула)
        status, _ = http(base, "POST", "/order", {"side": "sell", "price": "2", "size": 2},
                         token=token_b)
        assert status == 200
        second = next_event()
        assert second["book_rev"] > first["book_rev"]
        # событие при изменении личного баланса: моя покупка против чужой заявки
        status, _ = http(base, "POST", "/order", {"side": "buy", "price": "2", "size": 2},
                         token=token)
        assert status == 200
        third = next_event()
        assert third["user_rev"] > first["user_rev"] and third["book_rev"] > first["book_rev"]
    finally:
        connection.close()
