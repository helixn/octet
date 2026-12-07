from decimal import Decimal

from app.vicecity.market_book import Settlement, TrainingBook, quote_units


def test_buyer_covers_creator_fee_without_reducing_seller_proceeds():
    trade = Settlement(quote_units(Decimal("1"), 10), 10)
    assert trade.gross_usdt == 10
    assert trade.creator_vc == Decimal("0.001")
    assert trade.buyer_vc == Decimal("9.999")


def test_actual_prices_and_partial_fills_accrue_only_once():
    book = TrainingBook()
    book.orders = [["sell", Decimal("1.000001"), 2, False],
                   ["sell", Decimal("1.50"), 1, False]]
    qty, trade = book.submit("buy", Decimal("2"), 4)
    assert qty == 3
    assert trade.gross_usdt == Decimal("3.500002")
    assert book.creator_fee_vc_units == 3
    assert trade.buyer_vc + trade.creator_vc == 3
    assert book.levels("buy") == [(Decimal("2"), 1)]
    qty, waiting = book.submit("buy", Decimal("1"), 1)
    assert qty == waiting.creator_vc_units == 0
    assert book.creator_fee_vc_units == trade.creator_vc_units


def test_selling_and_splitting_execution_preserve_the_same_fee():
    book = TrainingBook()
    price = Decimal("1.010001")
    book.orders = [["buy", price, 3, False]]
    for _ in range(3):
        qty, trade = book.submit("sell", Decimal("1"), 1)
        assert qty == 1
        assert trade.gross_usdt == price
    assert book.creator_fee_vc_units == Settlement(quote_units(price, 3), 3).creator_vc_units
