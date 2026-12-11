"""Клиент кастодиальной биржи VC/USDT для кошелька Vice City.

Тонкий HTTP-слой поверх stdlib urllib + dilithium_py: вход по существующей
ML-DSA-65 паре кошелька (challenge/response), стакан, заявки, отмена, вывод,
списки выводов/пополнений и SSE-поток событий. Никакого GUI-подключений —
это заготовка для будущей интеграции во вкладку рынка.

    client = ExchangeClient("http://127.0.0.1:9400")
    client.login(wallet)                 # wallet = {"vk": bytes, "sk": bytes}
    client.book()
    client.order("buy", "2.000000", 5)
    for event in client.events():        # блокирующий генератор SSE
        ...
"""
from decimal import Decimal, InvalidOperation
import json
import urllib.error
import urllib.request

from dilithium_py.ml_dsa import ML_DSA_65

PRICE_SCALE = 10 ** 6


class ExchangeClient:
    def __init__(self, base_url, timeout=15):
        if not isinstance(base_url, str) or not base_url.startswith(("http://", "https://")):
            raise ValueError("Адрес биржи должен начинаться с http:// или https://.")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.token = None
        self.uid = None

    # ------------------------------------------------------------- транспорт
    def _request(self, method, path, body=None, auth=True):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if auth:
            if not self.token:
                raise ValueError("Сначала войдите на биржу (login).")
            headers["X-Auth-Token"] = self.token
        request = urllib.request.Request(self.base_url + path, data=data,
                                         method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")
            try:
                detail = json.loads(detail).get("error", detail)
            except (json.JSONDecodeError, AttributeError):
                pass
            raise ValueError(f"Биржа ответила {error.code}: {detail}") from None
        except OSError as error:
            raise ValueError(f"Сервер биржи недоступен: {error}") from None

    # ------------------------------------------------------------ авторизация
    def login(self, wallet):
        """Вход по ключам кошелька: challenge -> подпись ML-DSA -> session-токен."""
        try:
            vk, sk = wallet["vk"], wallet["sk"]
        except (TypeError, KeyError):
            raise ValueError("Ожидается кошелёк со словарем keys 'vk' и 'sk'.") from None
        challenge = self._request("POST", "/auth/challenge",
                                  {"vk": vk.hex()}, auth=False)["challenge"]
        signature = ML_DSA_65.sign(sk, bytes.fromhex(challenge))
        session = self._request("POST", "/auth/login",
                                {"vk": vk.hex(), "challenge": challenge,
                                 "sig": signature.hex()}, auth=False)
        self.token, self.uid = session["token"], session["uid"]
        return session

    # ------------------------------------------------------------------ рынок
    def book(self):
        return self._request("GET", "/book")

    def me(self):
        return self._request("GET", "/me")

    def order(self, side, price, size, **opts):
        if side not in ("buy", "sell"):
            raise ValueError("Сторона заявки: buy или sell.")
        if type(size) is not int or size < 1:
            raise ValueError("Объём заявки — целое число не меньше 1.")
        try:
            value = Decimal(str(price))
        except InvalidOperation:
            raise ValueError("Проверьте цену заявки.") from None
        if not value.is_finite() or value < 1 or value * PRICE_SCALE != int(value * PRICE_SCALE):
            raise ValueError("Цена — не ниже 1 USDT, сетка шесть знаков после запятой.")
        body = {"side": side, "price": str(value), "size": size}
        body.update(opts)
        return self._request("POST", "/order", body)

    def cancel(self, order_id, **opts):
        if type(order_id) is not int or order_id < 1:
            raise ValueError("Номер заявки — целое число больше нуля.")
        return self._request("DELETE", "/order", {"id": order_id, **opts})

    # ----------------------------------------------------------------- деньги
    def withdraw(self, asset, amount, dest, **opts):
        if asset not in ("vc", "usdt"):
            raise ValueError("Актив вывода: vc или usdt.")
        if asset == "vc":
            try:
                amount = int(str(amount))
            except (TypeError, ValueError):
                raise ValueError("Вывод VC — целое число монет.") from None
        elif amount is None or Decimal(str(amount)) <= 0:
            raise ValueError("Выберите сумму больше нуля.")
        if not isinstance(dest, str) or not dest.strip():
            raise ValueError("Укажите адрес получателя вывода.")
        body = {"asset": asset, "amount": str(amount), "dest": dest.strip()}
        body.update(opts)
        return self._request("POST", "/withdraw", body)

    def withdrawals(self):
        return self._request("GET", "/withdrawals")["withdrawals"]

    def deposits(self):
        return self._request("GET", "/deposits")["deposits"]

    # ------------------------------------------------------------------ SSE
    def events(self):
        """Генератор событий биржи: словари {"book_rev", "user_rev"}.

        Блокирующий: держит соединение, отдаёт каждое изменение ревизий;
        heartbeat-комментарии сервера фильтруются.
        """
        if not self.token:
            raise ValueError("Сначала войдите на биржу (login).")
        request = urllib.request.Request(self.base_url + "/events",
                                         headers={"X-Auth-Token": self.token,
                                                  "Accept": "text/event-stream"})
        try:
            response = urllib.request.urlopen(request, timeout=self.timeout)
        except OSError as error:
            raise ValueError(f"Поток событий недоступен: {error}") from None
        with response:
            for raw in response:
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith("data:"):
                    try:
                        yield json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
