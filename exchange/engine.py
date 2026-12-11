"""Многопользовательский стакан VC/USDT с арифметикой, идентичной TrainingBook.

Формулы СКОПИРОВАНЫ из ``app/vicecity/market_book.py`` (ветка
origin/wallet/market-depth) — повторено, а не импортировано, чтобы пакет
``exchange/`` был самодостаточным (stdlib):

    quote_units(price, qty) = int(price * 10**6) * qty          # gross в микро-USDT
    Settlement(gross).creator_units = gross * 10                # 10 б.п. с покупателя
    Settlement(gross).seller_units  = gross * 10**4
    Settlement(gross).buyer_units   = seller + creator          # = gross * 10010

Единицы USDT-баланса — 1e-10 USDT (LEDGER_DECIMALS = 10); VC — целые монеты.
Комиссию платит ПОКУПАТЕЛЬ исполненной суммы; исполнение идёт по цене
пассивной заявки (цена тейкера лучше — излишек не берётся). Цена >= 1 USDT,
сетка 1e-6, приоритет цена-время (FIFO внутри уровня), неисполненный
остаток остаётся в книге, свои заявки не исполняются против себя (ошибка),
бронь = сумма собственных открытых заявок, отмена освобождает бронь.

Каждая мутация баланса пишется в append-only журнал (rev, user, kind,
vc_delta, usdt_delta, fee_units, payload) — балансы пересчитываемы из
журнала: ``ExchangeEngine.audit()``.
"""
import json
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from exchange.store import FEE_ACCOUNT, RESERVE_ACCOUNT, StaleRevision

# --- константы, один-в-один с market_book.py --------------------------------
PRICE_SCALE = 10**6
CREATOR_FEE_BPS = 10
BASIS_POINTS = 10_000
LEDGER_DECIMALS = 10
USDT_RAW_DECIMALS = 6                      # SPL-гранулярность USDT (цепочка Solana)
USDT_RAW_STEP = 10 ** (LEDGER_DECIMALS - USDT_RAW_DECIMALS)   # 10**4


def quote_units(price, quantity):
    """Gross исполнения в микро-USDT — ровно как в TrainingBook."""
    return int(price * PRICE_SCALE) * quantity


def usdt(ledger_units):
    """Единицы ledger (1e-10) -> Decimal USDT."""
    return Decimal(f"{ledger_units}e-{LEDGER_DECIMALS}")


def usdt_str(ledger_units):
    """Десятичная строка без показателя и лишних нулей: '0', '6.006', '20'."""
    return f"{usdt(ledger_units):f}".rstrip("0").rstrip(".") or "0"


@dataclass(frozen=True)
class Settlement:
    """Gross сделки в микро-USDT; покупатель финансирует оба зачисления."""
    gross_micro: int

    @property
    def creator_units(self):
        return self.gross_micro * CREATOR_FEE_BPS

    @property
    def seller_units(self):
        return self.gross_micro * BASIS_POINTS

    @property
    def buyer_units(self):
        return self.seller_units + self.creator_units


def to_micro(price):
    """Decimal-цена -> цена на сетке 1e-6 (микроединицы), с валидацией."""
    if isinstance(price, float):
        price = Decimal(str(price))
    elif isinstance(price, int):
        price = Decimal(price)
    elif not isinstance(price, Decimal):
        try:
            price = Decimal(str(price))
        except InvalidOperation:
            raise ValueError("Проверьте цену и объём заявки.") from None
    try:
        finite = price.is_finite()
    except AttributeError:
        finite = False
    if not finite or price < 1 or price * PRICE_SCALE != int(price * PRICE_SCALE):
        raise ValueError("Проверьте цену и объём заявки.")
    return int(price * PRICE_SCALE)


class ExchangeEngine:
    """Один замок, одна SQLite-база, атомарные мутации balances+orders+journal."""

    def __init__(self, store, reserves=None):
        self.store = store
        self._lock = store.lock
        # Резерв сетевой комиссии на вывод, в единицах актива (VC / 1e-10 USDT).
        self.reserves = {"vc": 0, "usdt": 0}
        if reserves:
            self.reserves.update(reserves)

    # ------------------------------------------------------------ пользователи
    def register_user(self, vk_hex, address=""):
        return self.store.register_user(vk_hex, address, time.time())[0]

    def balances(self, uid):
        with self._lock:
            return self.store.balances(uid)

    def reserved(self, uid):
        """Бронь пользователя: покупка — USDT с комиссией, продажа — VC."""
        with self._lock:
            vc = units = 0
            for order in self.store.conn.execute(
                    "SELECT side, price_micro, size FROM orders WHERE owner=?", (uid,)):
                if order["side"] == "buy":
                    units += Settlement(order["price_micro"] * order["size"]).buyer_units
                else:
                    vc += order["size"]
            return vc, units

    def open_orders(self, uid):
        with self._lock:
            return [{"id": o["id"], "side": o["side"], "price": str(usdt_price(o["price_micro"])),
                     "price_micro": o["price_micro"], "size": o["size"]}
                    for o in self.store.conn.execute(
                        "SELECT id, side, price_micro, size FROM orders WHERE owner=? ORDER BY id",
                        (uid,))]

    # ------------------------------------------------------------------ стакан
    def book(self, levels=12):
        with self._lock:
            out = {"revision": self.store.book_rev()}
            for side, key in (("buy", "bids"), ("sell", "asks")):
                order = "DESC" if side == "buy" else "ASC"
                rows = self.store.conn.execute(
                    "SELECT price_micro, SUM(size) size FROM orders WHERE side=? "
                    "GROUP BY price_micro ORDER BY price_micro " + order,
                    (side,)).fetchall()
                out[key] = [[str(usdt_price(r["price_micro"])), r["size"]] for r in rows[:levels]]
            return out

    def current_revisions(self, uid=None):
        with self._lock:
            book_rev = self.store.book_rev()
            user_rev = self.store.user_rev(uid) if uid is not None else None
            return book_rev, user_rev

    # ------------------------------------------------------------- внутреннее
    def _append_journal(self, conn, rows):
        """rows: [(user, kind, vc_delta, usdt_delta, fee_units, payload_dict)]."""
        rev = conn.execute("SELECT value FROM meta WHERE key='book_rev'").fetchone()[0]
        for user, kind, vc_delta, usdt_delta, fee_units, payload in rows:
            rev += 1
            conn.execute("INSERT INTO journal VALUES (?,?,?,?,?,?,?)",
                         (rev, str(user), kind, vc_delta, usdt_delta, fee_units,
                          json.dumps(payload, ensure_ascii=False)))
        conn.execute("UPDATE meta SET value=? WHERE key='book_rev'", (rev,))
        return rev

    def _apply_delta(self, conn, user, vc_delta, usdt_delta):
        conn.execute(
            "UPDATE balances SET vc = vc + ?, usdt = usdt + ?, rev = rev + 1 WHERE user = ?",
            (vc_delta, usdt_delta, str(user)))

    # ------------------------------------------------------------------ заявки
    def submit(self, uid, side, price, size, expected_book_rev=None, expected_user_rev=None):
        """Исполнение против лежащих цен, FIFO внутри уровня; остаток — в книгу.

        Валидация, проверки брони и порядок матчинга — как TrainingBook.submit.
        """
        micro = to_micro(price)
        if side not in ("buy", "sell") or type(size) is not int or size < 1:
            raise ValueError("Проверьте цену и объём заявки.")
        with self._lock, self.store.write(expected_book_rev) as conn:
            if expected_user_rev is not None:
                current = conn.execute("SELECT rev FROM balances WHERE user=?", (str(uid),)).fetchone()
                if current is None or current["rev"] != expected_user_rev:
                    raise StaleRevision("Баланс обновился параллельной операцией. Повторите действие.")
            balance = conn.execute("SELECT vc, usdt FROM balances WHERE user=?", (str(uid),)).fetchone()
            if balance is None:
                raise ValueError("Пользователь не найден.")
            held_vc = held_units = 0
            for order in conn.execute("SELECT side, price_micro, size FROM orders WHERE owner=?", (uid,)):
                if order["side"] == "buy":
                    held_units += Settlement(order["price_micro"] * order["size"]).buyer_units
                else:
                    held_vc += order["size"]
            if side == "buy" and Settlement(micro * size).buyer_units > balance["usdt"] - held_units:
                raise ValueError("Недостаточно доступных USDT с учётом комиссии.")
            if side == "sell" and size > balance["vc"] - held_vc:
                raise ValueError("Недостаточно доступных VC.")

            # Приоритет цена-время: покупатель берёт дешёвые продажи снизу,
            # продавец — дорогие покупки сверху; внутри уровня — по id (FIFO).
            if side == "buy":
                sql = ("SELECT id, owner, price_micro, size FROM orders WHERE side='sell' "
                       "AND price_micro <= ? ORDER BY price_micro ASC, id ASC")
            else:
                sql = ("SELECT id, owner, price_micro, size FROM orders WHERE side='buy' "
                       "AND price_micro >= ? ORDER BY price_micro DESC, id ASC")
            remaining = size
            fills = []
            for order in conn.execute(sql, (micro,)):
                if order["owner"] == uid:
                    raise ValueError("Нельзя исполнять заявку против собственной. "
                                     "Сначала отмените встречную заявку.")
                fill = min(remaining, order["size"])
                fills.append((order, fill))
                remaining -= fill
                if remaining == 0:
                    break

            filled = size - remaining
            settled = Settlement(sum(o["price_micro"] * f for o, f in fills))
            journal_rows = []
            makers = {}
            for order, fill in fills:
                fill_settled = Settlement(order["price_micro"] * fill)
                # Покупателем исполненной суммы является та сторона, где сделка
                # закрыла ЛИМИТ ПОКУПКИ: тейкер-покупатель (side=buy) или
                # пассивная buy-заявка мейкера (side=sell). Комиссию платит он.
                if side == "buy":
                    maker_vc, maker_usdt = -fill, fill_settled.seller_units
                else:
                    maker_vc, maker_usdt = fill, -fill_settled.buyer_units
                acc = makers.setdefault(order["owner"], [0, 0])
                acc[0] += maker_vc
                acc[1] += maker_usdt
                left = order["size"] - fill
                if left:
                    conn.execute("UPDATE orders SET size=? WHERE id=?", (left, order["id"]))
                else:
                    conn.execute("DELETE FROM orders WHERE id=?", (order["id"],))
                journal_rows.append((order["owner"], "trade", maker_vc, maker_usdt, 0,
                                     {"order_id": order["id"], "taker": uid,
                                      "price_micro": order["price_micro"], "size": fill}))
            for maker, (vc_delta, usdt_delta) in makers.items():
                self._apply_delta(conn, maker, vc_delta, usdt_delta)
            if filled:
                self._apply_delta(conn, uid, filled if side == "buy" else -filled,
                                  -settled.buyer_units if side == "buy" else settled.seller_units)
                journal_rows.append((uid, "trade", filled if side == "buy" else -filled,
                                     -settled.buyer_units if side == "buy" else settled.seller_units,
                                     settled.creator_units,
                                     {"side": side, "price_micro": micro, "filled": filled}))
                if settled.creator_units:
                    # fee_units каждой сделки уходят в системный счёт reserve —
                    # аудит-прозрачность комиссий; резерв не тратится ничем,
                    # кроме admin reserve-add (который его только пополняет).
                    self._apply_delta(conn, RESERVE_ACCOUNT, 0, settled.creator_units)
                    journal_rows.append((RESERVE_ACCOUNT, "reserve", 0, settled.creator_units,
                                         settled.creator_units, {"taker": uid, "side": side}))
            order_id = None
            if remaining:
                order_id = conn.execute(
                    "INSERT INTO orders (owner, side, price_micro, size) VALUES (?,?,?,?)",
                    (uid, side, micro, remaining)).lastrowid
            book_rev = self._append_journal(conn, journal_rows) if journal_rows else \
                self._bump_book_rev(conn)
            user_rev = conn.execute("SELECT rev FROM balances WHERE user=?", (str(uid),)).fetchone()["rev"]
            return {
                "filled": filled,
                "remaining": remaining,
                "order_id": order_id,
                "fills": [{"order_id": o["id"], "maker": o["owner"],
                           "price": str(usdt_price(o["price_micro"])),
                           "price_micro": o["price_micro"], "size": f} for o, f in fills],
                "settled": {"gross_micro": settled.gross_micro,
                            "creator_units": settled.creator_units,
                            "seller_units": settled.seller_units,
                            "buyer_units": settled.buyer_units},
                "book_rev": book_rev,
                "user_rev": user_rev,
            }

    def _bump_book_rev(self, conn):
        rev = conn.execute("SELECT value FROM meta WHERE key='book_rev'").fetchone()[0] + 1
        conn.execute("UPDATE meta SET value=? WHERE key='book_rev'", (rev,))
        return rev

    def cancel(self, uid, order_id, expected_book_rev=None):
        """Отмена своей заявки; бронь освобождается самим удалением строки."""
        if type(order_id) is not int or order_id < 1:
            raise ValueError("Заявка не найдена")
        with self._lock, self.store.write(expected_book_rev) as conn:
            deleted = conn.execute("DELETE FROM orders WHERE id=? AND owner=?",
                                   (order_id, uid)).rowcount
            if deleted != 1:
                raise ValueError("Заявка не найдена")
            book_rev = self._bump_book_rev(conn)
            conn.execute("UPDATE balances SET rev = rev + 1 WHERE user=?", (str(uid),))
            return {"cancelled": order_id, "book_rev": book_rev}

    # ---------------------------------------------------------- депозиты/счета
    def credit(self, uid, asset, amount, kind="deposit", ref="", payload=None):
        """Зачисление пополнения (единицы актива). Идемпотентность — по ref в журнале."""
        if type(amount) is not int or amount <= 0:
            raise ValueError("Выберите сумму больше нуля.")
        payload = dict(payload or {})
        if ref:
            payload.setdefault("ref", ref)
        with self._lock, self.store.write() as conn:
            rows = [(uid, kind, amount if asset == "vc" else 0,
                     0 if asset == "vc" else amount, 0, payload)]
            self._apply_delta(conn, uid, rows[0][2], rows[0][3])
            return self._append_journal(conn, rows)

    # ------------------------------------------------------------------ выводы
    def request_withdrawal(self, uid, asset, amount, dest, expected_user_rev=None):
        """Вывод: списание суммы И резерва сетевой комиссии сразу на запросе.

        Строка проходит ``requested -> queued`` в одной транзакции: с момента
        запроса средства уже выведены из доступных.
        """
        if asset not in ("vc", "usdt"):
            raise ValueError("Неизвестный актив для вывода.")
        if type(amount) is not int or amount <= 0:
            raise ValueError("Выберите сумму больше нуля.")
        if asset == "usdt" and amount % USDT_RAW_STEP:
            raise ValueError("Сумма USDT для вывода должна быть кратна 0,000001 USDT.")
        if not _valid_dest(asset, dest):
            raise ValueError("Проверьте адрес получателя вывода.")
        reserve = self.reserves[asset]
        with self._lock, self.store.write() as conn:
            if expected_user_rev is not None:
                current = conn.execute("SELECT rev FROM balances WHERE user=?", (str(uid),)).fetchone()
                if current is None or current["rev"] != expected_user_rev:
                    raise StaleRevision("Баланс обновился параллельной операцией. Повторите действие.")
            balance = conn.execute("SELECT vc, usdt, rev FROM balances WHERE user=?", (str(uid),)).fetchone()
            if balance is None:
                raise ValueError("Пользователь не найден.")
            held_vc = held_units = 0
            for order in conn.execute("SELECT side, price_micro, size FROM orders WHERE owner=?", (uid,)):
                if order["side"] == "buy":
                    held_units += Settlement(order["price_micro"] * order["size"]).buyer_units
                else:
                    held_vc += order["size"]
            if asset == "vc" and amount + reserve > balance["vc"] - held_vc:
                raise ValueError("Недостаточно доступных VC для вывода.")
            if asset == "usdt" and amount + reserve > balance["usdt"] - held_units:
                raise ValueError("Недостаточно доступных USDT для вывода (с учётом брони заявок).")
            wid = self.store.add_withdrawal(uid, asset, amount, reserve, dest, "requested", time.time())
            self._apply_delta(conn, uid, -(amount + reserve) if asset == "vc" else 0,
                              0 if asset == "vc" else -(amount + reserve))
            self._append_journal(conn, [(uid, "withdraw",
                                         -(amount + reserve) if asset == "vc" else 0,
                                         0 if asset == "vc" else -(amount + reserve),
                                         0, {"withdrawal_id": wid, "reserve": reserve, "dest": dest})])
            conn.execute("UPDATE withdrawals SET state='queued' WHERE id=?", (wid,))
            return wid

    def mark_withdrawal_sent(self, wid, tx):
        """queued -> sent; резерв сетевой комиссии уходит на учётный счёт fee.

        Комиссии сделок (trade fee_units) копятся на системном reserve; этот
        резерв покрывает сетевые расходы вывода — это отдельный счёт «fee».
        """
        with self._lock, self.store.write() as conn:
            row = conn.execute("SELECT * FROM withdrawals WHERE id=?", (wid,)).fetchone()
            if row is None:
                raise ValueError("Заявка на вывод не найдена.")
            if row["state"] not in ("queued", "blocked"):
                raise ValueError(f"Вывод в состоянии «{row['state']}» — mark-sent невозможен.")
            reserve = row["fee_reserve"]
            if reserve:
                vc_delta = reserve if row["asset"] == "vc" else 0
                usdt_delta = reserve if row["asset"] == "usdt" else 0
                self._apply_delta(conn, FEE_ACCOUNT, vc_delta, usdt_delta)
                self._append_journal(conn, [(FEE_ACCOUNT, "fee", vc_delta, usdt_delta,
                                             0, {"withdrawal_id": wid, "note": "сетевая комиссия"})])
            else:
                self._bump_book_rev(conn)
            self.store.set_withdrawal_state(wid, "sent", tx=tx)
            return {"withdrawal_id": wid, "state": "sent", "tx": tx}

    def mark_withdrawal_confirmed(self, wid):
        with self._lock, self.store.write() as conn:
            row = conn.execute("SELECT state FROM withdrawals WHERE id=?", (wid,)).fetchone()
            if row is None:
                raise ValueError("Заявка на вывод не найдена.")
            if row["state"] != "sent":
                raise ValueError("Подтвердить можно только отправленный вывод.")
            self._bump_book_rev(conn)
            self.store.set_withdrawal_state(wid, "confirmed")
            return {"withdrawal_id": wid, "state": "confirmed"}

    def mark_withdrawal_error(self, wid, error):
        with self._lock:
            self.store.set_withdrawal_state(wid, "error", error=str(error)[:500])

    def block_withdrawal(self, wid, reason):
        """Подписчик ставит вывод в blocked с русской причиной (ждёт снятия триггера)."""
        reason = str(reason).strip()
        if not reason:
            raise ValueError("Причина блокировки не может быть пустой.")
        with self._lock:
            row = self.store.withdrawal(wid)
            if row is None:
                raise ValueError("Заявка на вывод не найдена.")
            if row["state"] not in ("queued", "blocked"):
                raise ValueError(f"Блокировка невозможна из состояния «{row['state']}».")
            self.store.set_withdrawal_state(wid, "blocked", error=reason[:500])
            return {"withdrawal_id": wid, "state": "blocked", "reason": reason}

    # ------------------------------------------------- системные счета (только пополнение)
    def reserve_add(self, asset, amount, note=""):
        """Admin-only пополнение накопителя комиссий «reserve».

        Резерв нигде не расходуется: ни ордера, ни выводы, ни mark-sent его не
        трогают. kind журнала — «reserve».
        """
        if asset not in ("vc", "usdt"):
            raise ValueError("Неизвестный актив резерва.")
        if type(amount) is not int or amount <= 0:
            raise ValueError("Сумма пополнения резерва должна быть целым числом больше нуля.")
        with self._lock, self.store.write() as conn:
            vc_delta = amount if asset == "vc" else 0
            usdt_delta = 0 if asset == "vc" else amount
            self._apply_delta(conn, RESERVE_ACCOUNT, vc_delta, usdt_delta)
            return self._append_journal(conn, [(RESERVE_ACCOUNT, "reserve", vc_delta, usdt_delta,
                                                0, {"note": note or "пополнение резерва (admin)"})])

    def system_accounts(self):
        """Скоплено на служебных счетах: reserve (комиссии сделок) и fee (сетевые)."""
        with self._lock:
            out = {}
            for account in (RESERVE_ACCOUNT, FEE_ACCOUNT):
                row = self.store.balances(account)
                out[account] = {"vc": row["vc"], "usdt": row["usdt"]}
            return out

    # ------------------------------------------------------------- наблюдатели
    def withdrawals(self, uid):
        with self._lock:
            return self.store.withdrawals_of(uid)

    def deposits(self, uid):
        with self._lock:
            return self.store.deposits_of(uid)

    # ------------------------------------------------------------------- аудит
    def audit(self):
        """Балансы из журнала == таблица балансов, иначе ValueError."""
        with self._lock:
            return self.store.audit_balances()


def usdt_price(price_micro):
    """Цена на сетке 1e-6 -> Decimal без экспоненты."""
    return Decimal(price_micro) / Decimal(PRICE_SCALE)


def _valid_dest(asset, dest):
    if not isinstance(dest, str) or not (4 <= len(dest) <= 128):
        return False
    if asset == "vc":
        # Прозрачный VC — 64 hex (commit = BLAKE2b-256(vk)), как код получателя.
        return len(dest) == 64 and all(c in "0123456789abcdefABCDEF" for c in dest)
    # Solana — base58 публичный ключ 32..44 символа.
    alphabet = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")
    return 32 <= len(dest) <= 44 and all(c in alphabet for c in dest)
