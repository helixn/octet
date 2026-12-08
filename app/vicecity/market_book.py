"""Accounting for the VC/USDT training market. All balances here are simulated."""
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal

# The price grid has six decimals. Four additional internal decimals preserve
# basis-point fees exactly across partial fills, even below one micro-USDT.
PRICE_SCALE = 10**6
CREATOR_FEE_BPS = 10
BASIS_POINTS = 10_000
LEDGER_DECIMALS = 10


def quote_units(price, quantity):
    return int(price * PRICE_SCALE) * quantity


def usdt(ledger_units):
    return Decimal(f"{ledger_units}e-{LEDGER_DECIMALS}")


@dataclass(frozen=True)
class Settlement:
    """Gross execution value in micro-USDT; the buyer funds both credits."""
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


class TrainingBook:
    def __init__(self, path=None):
        self.path = path
        self.revision = 0
        self.balance_vc = 100
        self.balance_units = 100 * 10**LEDGER_DECIMALS
        # Synthetic liquidity is visible only after the user selects training.
        self.creator_fee_units = 0
        self.orders = []
        for i in range(32):
            for side, cents in (("buy", 140 - i), ("sell", 144 + i)):
                self.orders.append([side, Decimal(cents) / 100, 8 + (i * 13 + cents) % 70, False])

        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS training (id INTEGER PRIMARY KEY, rev INTEGER, data TEXT)")
                db.execute("INSERT OR IGNORE INTO training VALUES (1, 0, ?)",
                           (self._encode(self.orders, self.balance_vc, self.balance_units, 0),))
                self._load(db)

    @staticmethod
    def _encode(orders, vc, units, fees):
        return json.dumps([[[side, str(price), size, own] for side, price, size, own in orders],
                           vc, units, fees])

    def _load(self, db):
        self.revision, data = db.execute("SELECT rev, data FROM training WHERE id=1").fetchone()
        rows, self.balance_vc, self.balance_units, self.creator_fee_units = json.loads(data)
        self.orders = [[s, Decimal(p), n, own] for s, p, n, own in rows]

    def _save(self, orders, vc, units, fees):
        if self.path is not None:
            try:
                with closing(sqlite3.connect(self.path)) as db, db:
                    updated = db.execute("UPDATE training SET rev=rev+1, data=? WHERE id=1 AND rev=?",
                                         (self._encode(orders, vc, units, fees), self.revision))
                    if updated.rowcount != 1:
                        self._load(db)
                        raise ValueError("Баланс обновился в другом окне. Проверьте заявку ещё раз.")
            except sqlite3.Error as error:
                raise ValueError("Не удалось сохранить учебную сделку.") from error
        self.orders, self.balance_vc, self.balance_units, self.creator_fee_units = orders, vc, units, fees
        self.revision += 1

    def reserved(self):
        vc = units = 0
        for side, price, count, own in self.orders:
            if own and side == "buy":
                units += Settlement(quote_units(price, count)).buyer_units
            elif own:
                vc += count
        return vc, units

    def cancel(self, order):
        if not order[3] or order not in self.orders:
            raise ValueError("Заявка не найдена")
        orders = self.orders.copy()
        orders.remove(order)
        self._save(orders, self.balance_vc, self.balance_units, self.creator_fee_units)

    def levels(self, side):
        sizes = {}
        for direction, price, count, _ in self.orders:
            if side == direction:
                sizes[price] = sizes.get(price, 0) + count
        return sorted(sizes.items(), reverse=side == "buy")

    def submit(self, side, price, count):
        """Fill against resting prices, FIFO within a level. Keep an unfilled remainder."""
        if (side not in ("buy", "sell") or type(count) is not int or count < 1
                or not price.is_finite() or price < 1 or price * PRICE_SCALE != int(price * PRICE_SCALE)):
            raise ValueError("Проверьте цену и объём заявки.")
        held_vc, held_units = self.reserved()
        if side == "buy" and Settlement(quote_units(price, count)).buyer_units > self.balance_units - held_units:
            raise ValueError("Недостаточно доступных USDT с учётом комиссии.")
        if side == "sell" and count > self.balance_vc - held_vc:
            raise ValueError("Недостаточно доступных VC.")
        remaining = count
        fills = []
        for order in sorted(self.orders, key=lambda x: x[1], reverse=side == "sell"):
            direction, limit, volume, own = order
            if direction == side or (limit > price if side == "buy" else limit < price):
                continue
            if own:
                raise ValueError("Сначала отмените встречную учебную заявку.")
            fill = min(remaining, volume)
            fills.append((order, fill))
            remaining -= fill
            if remaining == 0:
                break
        settled = Settlement(sum(quote_units(order[1], fill) for order, fill in fills))
        filled = count - remaining
        changes = {id(order): size for order, size in fills}
        orders = []
        for order in self.orders:
            direction, limit, volume, own = order
            left = volume - changes.get(id(order), 0)
            if left:
                orders.append([direction, limit, left, own])
        if remaining:
            orders.append([side, price, remaining, True])
        vc = self.balance_vc + (filled if side == "buy" else -filled)
        units = self.balance_units + (-settled.buyer_units if side == "buy" else settled.seller_units)
        self._save(orders, vc, units, self.creator_fee_units + settled.creator_units)
        return count - remaining, settled
