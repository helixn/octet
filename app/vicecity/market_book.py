"""Accounting for the VC/USDT training market. All balances here are simulated."""
from dataclasses import dataclass
from decimal import Decimal

# The price grid has six decimals. Four additional internal decimals preserve
# a one-basis-point fee exactly across partial fills, even below one micro-USDT.
PRICE_SCALE = 10**6
CREATOR_FEE_BPS = 1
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
    def __init__(self):
        # Synthetic liquidity is visible only after the user selects training.
        self.creator_fee_units = 0
        self.orders = []
        for i in range(32):
            for side, cents in (("buy", 140 - i), ("sell", 144 + i)):
                self.orders.append([side, Decimal(cents) / 100, 8 + (i * 13 + cents) % 70, False])

    def levels(self, side):
        sizes = {}
        for direction, price, count, _ in self.orders:
            if side == direction:
                sizes[price] = sizes.get(price, 0) + count
        return sorted(sizes.items(), reverse=side == "buy")

    def submit(self, side, price, count):
        """Fill against resting prices, FIFO within a level. Keep an unfilled remainder."""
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
        self.creator_fee_units += settled.creator_units
        for order, fill in fills:
            order[2] -= fill
        self.orders = [o for o in self.orders if o[2]]
        if remaining:
            self.orders.append([side, price, remaining, True])
        return count - remaining, settled
