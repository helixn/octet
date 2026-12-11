"""Тесты автоподписчика: политика риска, cooldown, velocity, рубильник.

Сети нет: HTTP к серверу (api), VC-broadcast (vc_send) и Solana-подпись
(solana) подменены моками; время инжектируется. Проверяется, что человек не
нужен в обычном потоке, но blocked-состояние с русской причиной возвращается,
когда политика не пройдена, а скомпрометированный «веб-сервер» без
signer-токена вообще не может запустить подписчик.
"""
import pytest

from exchange.signer import Signer

VC_DEST = "ab" * 32


class FakeApi:
    def __init__(self, queued=None, blocked=None):
        self.queues = {"queued": [dict(w) for w in (queued or [])],
                       "blocked": [dict(w) for w in (blocked or [])]}
        self.posts = []
        self.gets = []

    def get(self, path):
        self.gets.append(path)
        return {"withdrawals": [dict(w) for w in self.queues[path.split("state=")[1]]]}

    def post(self, path, body):
        self.posts.append((path, dict(body)))
        return {"ok": True}


class FakeSolana:
    def __init__(self, fail=None):
        self.fail = fail
        self.signed = []

    def sign_and_send(self, withdrawal):
        if self.fail:
            raise ValueError(self.fail)
        self.signed.append(withdrawal["id"])
        return f"sol-sig-{withdrawal['id']}"


def build_signer(tmp_path, api, policy=None, solana=None, now=None):
    clock = now or {"t": 1_000_000.0}
    config = {"policy": {"emergency_stop_file": str(tmp_path / "emergency_stop.flag"),
                         **(policy or {})},
              "state_db": str(tmp_path / "signer_state.sqlite3"),
              "alert_log": str(tmp_path / "alerts.log")}
    signer = Signer(config, api=api,
                    vc_send=lambda w: f"vc-tx-{w['id']}",
                    solana=solana or FakeSolana(),
                    now=lambda: clock["t"])
    return signer, clock


def withdrawal(wid=10, uid=1, asset="vc", amount=50, dest=VC_DEST, state="queued"):
    return {"id": wid, "uid": uid, "asset": asset, "amount": amount,
            "dest": dest, "state": state}


def test_happy_path_autosign_without_human(tmp_path):
    api = FakeApi(queued=[withdrawal()])
    signer, _clock = build_signer(tmp_path, api, policy={})
    result = signer.run_once()
    verdicts = [(r["verdict"], r.get("tx")) for r in result["processed"]]
    assert verdicts == [("sent", "vc-tx-10")]
    assert api.posts == [("/admin/withdrawal/10/mark-sent", {"tx": "vc-tx-10"})]
    assert signer._sent_count_hour() == 1


def test_per_withdraw_max_blocks(tmp_path):
    api = FakeApi(queued=[withdrawal(amount=150)])
    signer, _ = build_signer(tmp_path, api, policy={"per_withdraw_max_vc": 100})
    result = signer.run_once()
    assert result["processed"][0]["verdict"] == "blocked"
    assert "лимит на один вывод" in result["processed"][0]["reason"]
    assert api.posts == [("/admin/withdrawal/10/block",
                          {"reason": result["processed"][0]["reason"]})]
    with open(signer.alert_log, encoding="utf-8") as log:
        assert "заблокирован" in log.read()


def test_per_user_day_max_accumulates(tmp_path):
    api = FakeApi(queued=[withdrawal(wid=11, amount=50)])
    signer, clock = build_signer(tmp_path, api, policy={"per_user_day_max_vc": 150,
                                                        "per_withdraw_max_vc": 200})
    assert signer.run_once()["processed"][0]["verdict"] == "sent"
    api.queues["queued"] = [withdrawal(wid=12, amount=120)]
    result = signer.run_once()
    assert result["processed"][0]["verdict"] == "blocked"
    assert "Дневной лимит" in result["processed"][0]["reason"]
    # следующий UTC-день — лимит обнуляется
    clock["t"] += 86400
    api.queues["queued"] = [withdrawal(wid=12, amount=120, state="blocked")]
    api.posts.clear()
    assert signer.run_once()["processed"][0]["verdict"] == "sent"


def test_velocity_limit_per_hour(tmp_path):
    api = FakeApi(queued=[withdrawal(wid=21, amount=10), withdrawal(wid=22, amount=10,
                                                                    dest="cd" * 32),
                          withdrawal(wid=23, amount=10, dest="ef" * 32)])
    signer, clock = build_signer(tmp_path, api,
                                 policy={"max_withdrawals_per_hour": 2,
                                         "per_withdraw_max_vc": 100})
    verdicts = [r["verdict"] for r in signer.run_once()["processed"]]
    assert verdicts == ["sent", "sent", "blocked"]
    clock["t"] += 3601
    api.queues["queued"] = [withdrawal(wid=23, amount=10, dest="ef" * 32, state="blocked")]
    api.posts.clear()
    assert signer.run_once()["processed"][0]["verdict"] == "sent"


def test_new_address_cooldown_then_release(tmp_path):
    w = withdrawal(amount=10)
    api = FakeApi(queued=[w])
    signer, clock = build_signer(tmp_path, api, policy={"new_address_cooldown_hours": 24})
    result = signer.run_once()
    assert result["processed"][0]["verdict"] == "blocked"
    assert "Новый адрес" in result["processed"][0]["reason"]
    # повторный цикл: заявка уже blocked — не алертим дважды
    api.queues["queued"] = []
    api.queues["blocked"] = [dict(w, state="blocked")]
    api.posts.clear()
    assert signer.run_once()["processed"][0]["verdict"] == "blocked"
    assert api.posts == []
    # cooldown истёк — автоподпись без человека
    clock["t"] += 24 * 3600 + 1
    api.posts.clear()
    assert signer.run_once()["processed"][0]["verdict"] == "sent"
    assert api.posts == [("/admin/withdrawal/10/mark-sent", {"tx": "vc-tx-10"})]


def test_emergency_stop_file_freezes_signer(tmp_path):
    api = FakeApi(queued=[withdrawal()])
    signer, _ = build_signer(tmp_path, api, policy={})
    (tmp_path / "emergency_stop.flag").write_text("rubilnik", encoding="utf-8")
    assert signer.run_once() == {"stopped": True}
    assert api.gets == [] and api.posts == []
    (tmp_path / "emergency_stop.flag").unlink()
    assert signer.run_once()["processed"][0]["verdict"] == "sent"


def test_solana_failure_blocks_with_reason(tmp_path):
    api = FakeApi(queued=[withdrawal(wid=31, asset="usdt", amount=10**11,
                                     dest="9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM")])
    signer, _ = build_signer(tmp_path, api, policy={},
                             solana=FakeSolana(fail="Автоподпись USDT выключена."))
    result = signer.run_once()
    assert result["processed"][0]["verdict"] == "blocked"
    assert "Автоподпись USDT выключена" in result["processed"][0]["reason"]
    assert api.posts[0][0] == "/admin/withdrawal/31/block"


def test_signer_refuses_without_token(tmp_path, monkeypatch):
    monkeypatch.delenv("VC_EXCHANGE_SIGNER_TOKEN", raising=False)
    config = {"server_url": "http://127.0.0.1:1",
              "state_db": str(tmp_path / "s.sqlite3"),
              "policy": {"emergency_stop_file": str(tmp_path / "stop.flag")}}
    with pytest.raises(ValueError, match="токен"):
        Signer(config, vc_send=lambda w: "x", solana=FakeSolana())
