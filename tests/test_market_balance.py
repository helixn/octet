from decimal import Decimal
import pytest

from app.vicecity.market_book import TrainingBook, usdt


def test_internal_balance_fill_reserve_restart_and_cancel(tmp_path):
    path = tmp_path / "demo.sqlite3"
    book = TrainingBook(path)
    original_asks = book.levels("sell")
    price, amount = original_asks[0]
    filled, trade = book.submit("buy", price, amount + 1)
    assert filled == amount and book.balance_vc == 100 + amount
    assert usdt(book.balance_units) == 100 - price * amount * Decimal("1.001")
    assert usdt(trade.creator_units) == price * amount * Decimal("0.001")
    saved = TrainingBook(path)
    held_vc, held_units = saved.reserved()
    assert held_vc == 0 and usdt(held_units) == price * Decimal("1.001")
    assert saved.balance_units == book.balance_units
    saved.cancel(next(order for order in saved.orders if order[3]))
    assert TrainingBook(path).reserved() == (0, 0)
    assert saved.balance_units == book.balance_units


def test_reserved_funds_cannot_be_spent_twice_and_seller_receives_full_price():
    book = TrainingBook()
    book.submit("sell", Decimal("9"), 90)
    with pytest.raises(ValueError):
        book.submit("sell", Decimal("1"), 11)
    qty, trade = book.submit("sell", Decimal("1"), 3)
    assert qty == 3 and book.balance_vc == 97
    assert usdt(book.balance_units) == 100 + usdt(trade.seller_units)
    assert book.reserved()[0] == 90
    with pytest.raises(ValueError):
        book.submit("buy", Decimal("1"), 9999)


def test_two_windows_cannot_overwrite_and_accounts_are_isolated(tmp_path):
    path = tmp_path / "alice.sqlite3"
    first, stale = TrainingBook(path), TrainingBook(path)
    first.submit("buy", Decimal("1"), 40)
    with pytest.raises(ValueError):
        stale.submit("buy", Decimal("1"), 40)
    assert stale.reserved() == first.reserved()
    assert TrainingBook(tmp_path / "bob.sqlite3").reserved() == (0, 0)
