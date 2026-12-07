"""Accounting for the VC/USDT training market. All balances here are simulated."""
from dataclasses import dataclass
from decimal import Decimal

# USDT prices use six decimals. Training VC balances use 1/10,000 VC so that
# the fee accumulates exactly, independently of the USDT price and fill size.
PRICE_SCALE = 10**6
CREATOR_FEE_BPS = 1
BASIS_POINTS = 10_000


def quote_units(price, quantity):
    return int(price * PRICE_SCALE) * quantity


@dataclass(frozen=True)
class Settlement:
    """The seller receives the entire USDT amount. The buyer receives VC net of the fee."""
    gross_micro: int
    filled_vc: int

    @property
    def gross_usdt(self):
        return Decimal(f"{self.gross_micro}e-6")

    @property
    def creator_vc_units(self):
        return self.filled_vc * CREATOR_FEE_BPS

    @property
    def creator_vc(self):
        return Decimal(f"{self.creator_vc_units}e-4")

    @property
    def buyer_vc(self):
        units = self.filled_vc * BASIS_POINTS - self.creator_vc_units
        return Decimal(f"{units}e-4")


class TrainingBook:
    def __init__(self):
        # Synthetic liquidity is visible only after the user selects training.
        self.creator_fee_vc_units = 0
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
        settled = Settlement(sum(quote_units(order[1], fill) for order, fill in fills),
                             count - remaining)
        self.creator_fee_vc_units += settled.creator_vc_units
        for order, fill in fills:
            order[2] -= fill
        self.orders = [o for o in self.orders if o[2]]
        if remaining:
            self.orders.append([side, price, remaining, True])
        return count - remaining, settled
