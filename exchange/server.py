"""HTTP-сервер кастодиальной биржи VC/USDT: ThreadingHTTPServer, JSON, stdlib.

Авторизация пользователя — ML-DSA-65 challenge/response (FIPS 204, dilithium_py):
``POST /auth/challenge {vk}`` выдаёт одноразовый 32-байтовый nonce,
``POST /auth/login {vk, challenge, sig}`` проверяет подпись над nonce и выдаёт
session-токен; пользователь регистрируется по vk. Повторная выдача того же
nonce отвергается.

Пользовательские эндпоинты (заголовок ``X-Auth-Token`` или ``Bearer``):
    GET    /book            уровни стакана с обеих сторон + revision
    GET    /me              балансы, бронь, открытые заявки
    POST   /order           {side, price, size} -> сделки + остаток
    DELETE /order           {id}
    POST   /withdraw        {asset:"vc"|"usdt", amount, dest}
    GET    /withdrawals     свои выводы
    GET    /deposits        свои пополнения
    GET    /events          SSE: ревизия книги + баланс
    GET    /healthz         служебное состояние + накопленные комиссии

Служебные эндпоинты (токены из env, никогда не в конфигах):
    GET    /admin/withdrawals?state=…          — admin или signer
    POST   /admin/withdrawal/{id}/mark-sent    — admin или signer (подписчик)
    POST   /admin/withdrawal/{id}/block        — admin или signer (политика)
    POST   /admin/reserve/add {asset, amount}  — только admin

Состояния вывода: requested -> queued (средства списаны на запросе вместе с
резервом сетевой комиссии) -> sent(tx) -> confirmed; отдельное состояние
blocked — подписчик заблокировал по политике (русская причина в error).

Состояние движка сериализуется одним замком; обработчики HTTP тонкие.
"""
import argparse
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dilithium_py.ml_dsa import ML_DSA_65

from exchange.engine import ExchangeEngine, LEDGER_DECIMALS, usdt_str
from exchange.store import RESERVE_ACCOUNT, StaleRevision, Store
from exchange.chains.vc_chain import vc_address

MAX_BODY = 64 * 1024
NONCE_TTL = 300.0
ADMIN_PATH_RE = re.compile(r"^/admin/withdrawal/(\d+)/(mark-sent|block)$")


def parse_amount(asset, raw):
    """Человекочитаемая сумма -> единицы движка (VC — целые, USDT — 1e-10)."""
    if asset == "vc":
        try:
            value = int(str(raw))
        except (TypeError, ValueError):
            raise ValueError("Вывод VC возможен целым количеством VC.") from None
        if value <= 0:
            raise ValueError("Выберите сумму больше нуля.")
        return value
    try:
        value = Decimal(str(raw))
        units = int(value.scaleb(LEDGER_DECIMALS))
    except (TypeError, ValueError, InvalidOperation):
        raise ValueError("Проверьте сумму вывода.") from None
    if value <= 0 or Decimal(str(raw)) * 10 ** LEDGER_DECIMALS != units:
        raise ValueError("Проверьте сумму вывода (точность до 1e-10 USDT).")
    return units


class ExchangeApp:
    """Состояние приложения: движок, nonce-ы, сессии, токен-конфиг."""

    def __init__(self, engine, config=None):
        self.engine = engine
        self.config = config or {}
        self.admin_token_env = self.config.get("admin_token_env", "VC_EXCHANGE_ADMIN_TOKEN")
        self.signer_token_env = self.config.get("signer_token_env", "VC_EXCHANGE_SIGNER_TOKEN")
        self._auth_lock = threading.Lock()
        self._pending = {}       # challenge_hex -> (vk_hex, deadline)
        self._sessions = {}      # token -> uid
        self.stop_event = threading.Event()

    # ------------------------------------------------------------- авторизация
    def _issue_challenge(self, vk_hex):
        vk_hex = (vk_hex or "").lower()
        try:
            vk = bytes.fromhex(vk_hex)
        except ValueError:
            raise ValueError("Ключ vk должен быть шестнадцатеричной строкой.") from None
        if len(vk) < 32:
            raise ValueError("Ключ vk слишком короткий.")
        challenge = secrets.token_bytes(32)
        now = time.time()
        with self._auth_lock:
            for stale in [k for k, (_, deadline) in self._pending.items() if deadline < now]:
                self._pending.pop(stale, None)
            nonce_hex = challenge.hex()
            self._pending[nonce_hex] = (vk_hex, now + NONCE_TTL)
        return nonce_hex

    def _login(self, vk_hex, challenge_hex, sig_hex):
        vk_hex = (vk_hex or "").lower()
        try:
            vk = bytes.fromhex(vk_hex)
            challenge = bytes.fromhex(challenge_hex or "")
            sig = bytes.fromhex(sig_hex or "")
        except (TypeError, ValueError):
            raise ValueError("vk, challenge и sig должны быть шестнадцатеричными строками.") from None
        with self._auth_lock:
            pending = self._pending.pop(challenge_hex.lower(), None)
        # Nonce одноразовый: повторный login (replay) уже не находит вызов.
        if pending is None or pending[1] < time.time():
            raise PermissionError("Запрос входа не найден, уже использован или устарел. "
                                  "Запросите challenge заново.")
        if pending[0] != vk_hex:
            raise PermissionError("Вызов выдан для другого ключа.")
        if not ML_DSA_65.verify(vk, challenge, sig):
            raise PermissionError("Подпись не прошла проверку ML-DSA-65.")
        uid = self.engine.register_user(vk_hex, vc_address(vk))
        token = secrets.token_hex(32)
        with self._auth_lock:
            self._sessions[token] = uid
        return token, uid

    def uid_for_token(self, token):
        with self._auth_lock:
            return self._sessions.get(token)

    # --------------------------------------------------------------- токены
    def _env_token(self, env_name):
        return os.environ.get(env_name, "")

    def check_privileged(self, header_token, admin_only=False):
        token = header_token or ""
        if not token:
            raise PermissionError("Требуется служебный токен.")
        admin = self._env_token(self.admin_token_env)
        if admin and hmac.compare_digest(token, admin):
            return "admin"
        if admin_only:
            raise PermissionError("Этот эндпоинт доступен только административному токену.")
        signer = self._env_token(self.signer_token_env)
        if signer and hmac.compare_digest(token, signer):
            return "signer"
        raise PermissionError("Служебный токен не распознан.")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "VCExchange/1"

    # ------------------------------------------------------------- утилиты
    def log_message(self, fmt, *args):  # тихий сервер: спам в тестах не нужен
        if getattr(self.server.app, "verbose", False):
            super().log_message(fmt, *args)

    def _json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _error(self, error):
        if isinstance(error, PermissionError):
            self._json(401 if "токен" not in str(error).lower() else 403, {"error": str(error)})
        elif isinstance(error, StaleRevision):
            self._json(409, {"error": str(error)})
        else:
            self._json(400, {"error": str(error)})

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("Слишком большое тело запроса.")
        if not length:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("Ожидался корректный JSON.") from None
        if not isinstance(data, dict):
            raise ValueError("Ожидался JSON-объект.")
        return data

    def _token(self):
        token = self.headers.get("X-Auth-Token")
        if not token:
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                token = auth[7:].strip()
        return token

    def _uid(self):
        uid = self.server.app.uid_for_token(self._token())
        if uid is None:
            raise PermissionError("Требуется авторизация.")
        return uid

    def _query(self):
        return parse_qs(urlparse(self.path).query)

    # --------------------------------------------------------------- роутинг
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method):
        app = self.server.app
        path = urlparse(self.path).path
        try:
            if (method, path) == ("GET", "/healthz"):
                return self._healthz()
            if (method, path) == ("POST", "/auth/challenge"):
                return self._json(200, {"challenge": app._issue_challenge(self._body().get("vk"))})
            if (method, path) == ("POST", "/auth/login"):
                body = self._body()
                token, uid = app._login(body.get("vk"), body.get("challenge"), body.get("sig"))
                return self._json(200, {"token": token, "uid": uid})

            admin_match = ADMIN_PATH_RE.match(path)
            if method == "GET" and path == "/admin/withdrawals":
                app.check_privileged(self._token())
                state = (self._query().get("state") or [None])[0]
                return self._json(200, {"withdrawals": app.engine.store.all_withdrawals(state)})
            if method == "POST" and admin_match:
                wid, action = int(admin_match.group(1)), admin_match.group(2)
                app.check_privileged(self._token())
                body = self._body()
                if action == "mark-sent":
                    tx = str(body.get("tx") or "").strip()
                    if not tx:
                        raise ValueError("Не передали hash транзакции (tx).")
                    return self._json(200, app.engine.mark_withdrawal_sent(wid, tx))
                return self._json(200, app.engine.block_withdrawal(wid, body.get("reason")))
            if method == "POST" and path == "/admin/reserve/add":
                app.check_privileged(self._token(), admin_only=True)
                body = self._body()
                asset = body.get("asset")
                amount = parse_amount(asset if asset in ("vc", "usdt") else "?", body.get("amount"))
                rev = app.engine.reserve_add(asset, amount, str(body.get("note") or ""))
                return self._json(200, {"journal_rev": rev, "system": app.engine.system_accounts()})

            uid = self._uid()
            if (method, path) == ("GET", "/book"):
                return self._json(200, app.engine.book())
            if (method, path) == ("GET", "/me"):
                balances = app.engine.balances(uid)
                vc_held, units_held = app.engine.reserved(uid)
                return self._json(200, {
                    "uid": uid,
                    "balances": {"vc": balances["vc"],
                                 "usdt": balances["usdt"],
                                 "usdt_human": usdt_str(balances["usdt"])},
                    "reserved": {"vc": vc_held, "usdt": units_held,
                                 "usdt_human": usdt_str(units_held)},
                    "open_orders": app.engine.open_orders(uid),
                    "user_rev": balances["rev"],
                })
            if (method, path) == ("POST", "/order"):
                body = self._body()
                result = app.engine.submit(
                    uid, body.get("side"), body.get("price"), body.get("size"),
                    expected_book_rev=body.get("expected_book_rev"),
                    expected_user_rev=body.get("expected_user_rev"))
                return self._json(200, result)
            if (method, path) == ("DELETE", "/order"):
                body = self._body()
                order_id = body.get("id")
                return self._json(200, app.engine.cancel(uid, order_id,
                                                         expected_book_rev=body.get("expected_book_rev")))
            if (method, path) == ("POST", "/withdraw"):
                body = self._body()
                asset = body.get("asset")
                if asset not in ("vc", "usdt"):
                    raise ValueError("Актив вывода: vc или usdt.")
                amount = parse_amount(asset, body.get("amount"))
                wid = app.engine.request_withdrawal(uid, asset, amount, body.get("dest"),
                                                    expected_user_rev=body.get("expected_user_rev"))
                return self._json(200, app.engine.store.withdrawal(wid))
            if (method, path) == ("GET", "/withdrawals"):
                return self._json(200, {"withdrawals": app.engine.withdrawals(uid)})
            if (method, path) == ("GET", "/deposits"):
                return self._json(200, {"deposits": app.engine.deposits(uid)})
            if (method, path) == ("GET", "/events"):
                return self._events(uid)
            self._json(404, {"error": "Неизвестный запрос."})
        except Exception as error:
            # Единая HTTP-граница: ожидаемые ошибки -> 4xx с русским текстом,
            # случайные — 500 без утечки деталей.
            if isinstance(error, (PermissionError, StaleRevision, ValueError)):
                return self._error(error)
            self._json(500, {"error": "Внутренняя ошибка сервера."})

    # ---------------------------------------------------------------- служебное
    def _healthz(self):
        app = self.server.app
        book_rev, _ = app.engine.current_revisions()
        system = app.engine.system_accounts()
        self._json(200, {
            "ok": True,
            "book_rev": book_rev,
            "reserve": system[RESERVE_ACCOUNT],   # накопленные комиссии сделок
            "fee": system["fee"],                 # резервы сетевых комиссий выводов
        })

    def _events(self, uid):
        """SSE: событие при изменении ревизии книги или личного баланса."""
        app = self.server.app
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        last = None
        heartbeat = time.time() + 2.0
        try:
            while not app.stop_event.is_set():
                book_rev, user_rev = app.engine.current_revisions(uid)
                if (book_rev, user_rev) != last:
                    last = (book_rev, user_rev)
                    payload = json.dumps({"book_rev": book_rev, "user_rev": user_rev},
                                         ensure_ascii=False)
                    self.wfile.write(f"event: state\ndata: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                elif time.time() >= heartbeat:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    heartbeat = time.time() + 2.0
                time.sleep(0.1)
        except OSError:
            pass


class ExchangeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, app, host="127.0.0.1", port=0):
        super().__init__((host, port), Handler)
        self.app = app

    def serve_in_thread(self):
        thread = threading.Thread(target=self.serve_forever, daemon=True)
        thread.start()
        return thread


def load_config(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def make_engine(config):
    reserves_raw = (config or {}).get("withdrawal_fee_reserve", {})
    reserves = {"vc": int(reserves_raw.get("vc", 0))}
    reserves["usdt"] = parse_amount("usdt", reserves_raw.get("usdt", 0)) if reserves_raw.get("usdt") else 0
    return ExchangeEngine(Store(config.get("db", "exchange.sqlite3")), reserves=reserves)


def _start_chain_pollers(app, config):
    """Опциональные наблюдатели цепочек (в тестах не запускаются: нет rpc)."""
    from exchange.chains.solana_chain import SolanaDepositor, solana_post
    from exchange.chains.vc_chain import VCDepositor, http_fetch

    poll_seconds = float(config.get("poll_seconds", 15))
    seed_file = config.get("seed_file")
    seed = bytes.fromhex(Path(seed_file).read_text(encoding="utf-8").strip()) if seed_file else None

    if config.get("node_rpc") and seed:
        depositor = VCDepositor(config["node_rpc"], http_fetch, app.engine, seed, config)

        def vc_loop():
            while not app.stop_event.wait(poll_seconds):
                try:
                    depositor.scan_once()
                except Exception as error:
                    # наблюдатель живёт вечно: одна неудачная итерация не убивает тред
                    print(f"[vc-depositor] {error}", file=sys.stderr)

        threading.Thread(target=vc_loop, daemon=True).start()

    if config.get("solana_rpc"):
        solana = SolanaDepositor(config["solana_rpc"], solana_post(config["solana_rpc"]),
                                 app.engine, config)

        def sol_loop():
            while not app.stop_event.wait(poll_seconds):
                try:
                    solana.scan_once()
                except Exception as error:
                    print(f"[solana-depositor] {error}", file=sys.stderr)

        threading.Thread(target=sol_loop, daemon=True).start()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Сервер кастодиальной биржи VC/USDT")
    parser.add_argument("--config", required=True, help="путь к JSON-конфигу")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    args = parser.parse_args(argv)

    config = load_config(args.config)
    engine = make_engine(config)
    app = ExchangeApp(engine, config)
    server = ExchangeServer(app,
                            host=args.host or config.get("host", "127.0.0.1"),
                            port=args.port or int(config.get("port", 9400)))
    _start_chain_pollers(app, config)
    print(f"Биржа VC/USDT слушает http://{server.server_address[0]}:{server.server_address[1]}",
          file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
