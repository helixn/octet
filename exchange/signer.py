"""Автономный подписчик выводов биржи (отдельный процесс, отдельный токен).

Человек в контуре НЕ участвует: подписчик сам опрашивает сервер о queued /
blocked выводах, прогоняет их через политику риска и, если всё чисто, подписывает
и отправляет в цепочку (VC — сборка/подпись/POST /api/tx; Solana — solders-контур),
затем отмечает mark-sent служебным SIGNER-токеном. Скомпрометированный
веб-сервер без signer-токена и без ключей подписать ничего не может: ключи и
токен живут только здесь (на практике — другая машина в LAN).

Политика (config.policy):
    per_user_day_max_usdt / per_user_day_max_vc  — дневной лимит на
        пользователя (UTC-сутки),
    per_withdraw_max_usdt / per_withdraw_max_vc  — лимит на один вывод,
    new_address_cooldown_hours                   — первый вывод на новый dest
        получает паузу безопасности до первой отправки,
    max_withdrawals_per_hour                     — общая скорость подписчика,
    emergency_stop_file                          — файл-рубильник: пока файл
        существует, подписчик ничего не подписывает (снятие — руками человека).

Не прошёл политику -> вывод в state=blocked с русской причиной и алерт-лог.
Прошёл -> broadcast -> POST /admin/withdrawal/{id}/mark-sent {tx}.

Весь сетевой ввод-вывод (сервер и обе цепочки) внедряется: api, vc_send,
solana — тесты подменяют моками.
"""
import argparse
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sent (
    id    INTEGER PRIMARY KEY AUTOINCREMENT,
    wid   INTEGER NOT NULL UNIQUE,
    uid   INTEGER NOT NULL,
    asset TEXT NOT NULL,
    amount INTEGER NOT NULL,
    dest  TEXT NOT NULL,
    ts    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS dests (
    dest       TEXT PRIMARY KEY,
    first_seen REAL NOT NULL
);
"""


class SignerHttpApi:
    """HTTP к серверу биржи с SERVICE-токеном в X-Auth-Token."""

    def __init__(self, server_url, token):
        self.server_url = server_url.rstrip("/")
        self.token = token

    def get(self, path):
        request = urllib.request.Request(self.server_url + path, method="GET",
                                         headers={"X-Auth-Token": self.token})
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))

    def post(self, path, body):
        request = urllib.request.Request(
            self.server_url + path, data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json", "X-Auth-Token": self.token})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")
            try:
                detail = json.loads(detail).get("error", detail)
            except json.JSONDecodeError:
                pass
            raise ValueError(f"Сервер ответил {error.code}: {detail}") from None


def _policy_amount_usdt(raw):
    return int(Decimal(str(raw)).scaleb(10)) if raw is not None else None


class Signer:
    def __init__(self, config, api=None, vc_send=None, solana=None,
                 now=time.time, state_db=None):
        self.config = config
        self.policy = config.get("policy", {})
        self._now = now
        self.token = os.environ.get(
            config.get("signer_token_env", "VC_EXCHANGE_SIGNER_TOKEN"), "")
        if api is None:
            if not self.token:
                raise ValueError("Переменная окружения signer-токена не задана — "
                                 "подписчик не может обращаться к серверу.")
            api = SignerHttpApi(config["server_url"], self.token)
        self.api = api
        self.state = sqlite3.connect(str(state_db or config.get("state_db", "signer.sqlite3")))
        self.state.executescript(SCHEMA)
        self.alert_log = config.get("alert_log")
        self.emergency_stop_file = self.policy.get("emergency_stop_file",
                                                   "emergency_stop.flag")
        # Цепочки: внедряемые колбэки withdrawal -> tx hash.
        if vc_send is None:
            from exchange.chains.vc_chain import build_and_send_vc_withdrawal, http_fetch
            seed = bytes.fromhex(Path(config["seed_file"]).read_text(encoding="utf-8").strip())

            def vc_send(withdrawal, _rpc=config["node_rpc"], _seed=seed):
                return build_and_send_vc_withdrawal(_rpc, http_fetch, _seed, withdrawal)
        self.vc_send = vc_send
        if solana is None:
            from exchange.chains.solana_chain import SolanaWithdrawalSigner, solana_post
            solana = SolanaWithdrawalSigner(config.get("solana_rpc"),
                                            solana_post(config.get("solana_rpc")), config)
        self.solana = solana

    # --------------------------------------------------------------- алерты
    def _alert(self, message):
        line = f"[signer {time.strftime('%Y-%m-%d %H:%M:%S')}] {message}"
        print(line, file=sys.stderr)
        if self.alert_log:
            with open(self.alert_log, "a", encoding="utf-8") as sink:
                sink.write(line + "\n")

    # -------------------------------------------------------------- политика
    def _day_start(self):
        now = self._now()
        return now - (now % 86400)              # UTC-сутки

    def _sent_count_hour(self):
        row = self.state.execute("SELECT COUNT(*) FROM sent WHERE ts > ?",
                                 (self._now() - 3600,)).fetchone()
        return row[0]

    def _sent_day(self, uid, asset):
        row = self.state.execute(
            "SELECT COALESCE(SUM(amount),0) FROM sent WHERE uid=? AND asset=? AND ts >= ?",
            (uid, asset, self._day_start())).fetchone()
        return row[0]

    def _policy_reason(self, withdrawal):
        """None — можно подписывать; иначе русская причина блокировки."""
        asset = withdrawal["asset"]
        amount = int(withdrawal["amount"])
        limit_key = "per_withdraw_max_usdt" if asset == "usdt" else "per_withdraw_max_vc"
        limit = self.policy.get(limit_key)
        if limit is not None:
            limit = _policy_amount_usdt(limit) if asset == "usdt" else int(limit)
            if amount > limit:
                return ("Превышен лимит на один вывод: запрошено "
                        f"{amount}, разрешено не более {limit}.")
        day_key = "per_user_day_max_usdt" if asset == "usdt" else "per_user_day_max_vc"
        day_max = self.policy.get(day_key)
        if day_max is not None:
            day_max = _policy_amount_usdt(day_max) if asset == "usdt" else int(day_max)
            if self._sent_day(withdrawal["uid"], asset) + amount > day_max:
                return ("Дневной лимит пользователя исчерпан: лимит "
                        f"{day_max}, уже выведено {self._sent_day(withdrawal['uid'], asset)}, "
                        f"запрошено {amount}.")
        per_hour = self.policy.get("max_withdrawals_per_hour")
        if per_hour is not None and self._sent_count_hour() >= int(per_hour):
            return (f"Лимит скорости подписчика: не более {int(per_hour)} выводов в час — "
                    "пауза до следующего окна.")
        cooldown_hours = self.policy.get("new_address_cooldown_hours")
        if cooldown_hours:
            dest = withdrawal["dest"]
            row = self.state.execute("SELECT first_seen FROM dests WHERE dest=?",
                                     (dest,)).fetchone()
            if row is None:
                self.state.execute("INSERT INTO dests VALUES (?,?)", (dest, self._now()))
                self.state.commit()
                row = (self._now(),)
            waited = self._now() - row[0]
            need = float(cooldown_hours) * 3600.0
            if waited < need:
                return (f"Новый адрес получателя: пауза безопасности {cooldown_hours} ч "
                        f"(осталось {int(need - waited)} с).")
        return None

    # ------------------------------------------------------------- действия
    def _broadcast(self, withdrawal):
        if withdrawal["asset"] == "vc":
            return self.vc_send(withdrawal)
        return self.solana.sign_and_send(withdrawal)

    def _record_sent(self, withdrawal):
        self.state.execute(
            "INSERT OR REPLACE INTO sent (wid, uid, asset, amount, dest, ts) VALUES (?,?,?,?,?,?)",
            (withdrawal["id"], withdrawal["uid"], withdrawal["asset"],
             int(withdrawal["amount"]), withdrawal["dest"], self._now()))
        self.state.commit()

    def process(self, withdrawal):
        """Одна заявка: политика -> broadcast -> mark-sent. Возвращает вердикт."""
        reason = self._policy_reason(withdrawal)
        if reason:
            if withdrawal["state"] != "blocked":
                self.api.post(f"/admin/withdrawal/{withdrawal['id']}/block",
                              {"reason": reason})
                self._alert(f"вывод #{withdrawal['id']} ({withdrawal['asset']}) "
                            f"заблокирован: {reason}")
            return {"withdrawal_id": withdrawal["id"], "verdict": "blocked", "reason": reason}
        try:
            tx = self._broadcast(withdrawal)
        except (ValueError, OSError) as error:
            reason = f"Не удалось отправить вывод в сеть: {error}"
            if withdrawal["state"] != "blocked":
                self.api.post(f"/admin/withdrawal/{withdrawal['id']}/block",
                              {"reason": reason})
            self._alert(f"вывод #{withdrawal['id']}: {reason}")
            return {"withdrawal_id": withdrawal["id"], "verdict": "blocked", "reason": reason}
        self.api.post(f"/admin/withdrawal/{withdrawal['id']}/mark-sent", {"tx": str(tx)})
        self._record_sent(withdrawal)
        self._alert(f"вывод #{withdrawal['id']} отправлен: {tx}")
        return {"withdrawal_id": withdrawal["id"], "verdict": "sent", "tx": tx}

    def run_once(self):
        if os.path.exists(self.emergency_stop_file):
            self._alert("АВАРИЙНАЯ ОСТАНОВКА: файл-рубильник существует — "
                        "подписчик бездействует (снятие — только человеком).")
            return {"stopped": True}
        results = []
        for state in ("blocked", "queued"):          # снятые триггеры — в приоритете
            try:
                payload = self.api.get(f"/admin/withdrawals?state={state}")
            except (ValueError, OSError) as error:
                self._alert(f"опрос сервера не удался: {error}")
                return {"error": str(error)}
            for withdrawal in payload.get("withdrawals", []):
                results.append(self.process(withdrawal))
        return {"processed": results}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Автоподписчик выводов биржи VC/USDT")
    parser.add_argument("--config", required=True)
    parser.add_argument("--once", action="store_true", help="один цикл и выход")
    args = parser.parse_args(argv)

    config = json.loads(Path(args.config).read_text(encoding="utf-8"))
    env_name = config.get("signer_token_env", "VC_EXCHANGE_SIGNER_TOKEN")
    if not os.environ.get(env_name):
        print(f"Подписчик не запущен: переменная {env_name} не задана.\n"
              "С signer-токеном и ключами живёт только эта машина — "
              "задайте токен в окружении.", file=sys.stderr)
        return 1
    signer = Signer(config)
    poll = float(config.get("poll_seconds", 20))
    while True:
        signer.run_once()
        if args.once:
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
