"""Единички движка VC/USDT: арифметика комиссии, бронь, FIFO, журнал, резерв.

Формулы — копия семантики market_book.TrainingBook (origin/wallet/market-depth):
fee 10 б.п. с покупателя gross, buyer_units = gross*10010 (единицы 1e-10),
seller_units = gross*10000, creator_units = gross*10.
"""
import random
from decimal import Decimal

import pytest

from exchange.engine import (ExchangeEngine, Settlement, quote_units, to_micro,
                             usdt, USDT_RAW_STEP)
from exchange.store import FEE_ACCOUNT, RESERVE_ACCOUNT, Store

VK_A = "aa" * 976
VK_B = "bb" * 976
VK_C = "cc" * 976


def make_engine(tmp_path, reserves=None):
    engine = ExchangeEngine(Store(tmp_path / "book.sqlite3"), reserves=reserves)
    return engine


def fund(engine, uid, vc=0, units=0):
    if vc:
        engine.credit(uid, "vc", vc)
    if units:
        engine.credit(uid, "usdt", units)


def test_settlement_formulas_are_exact_copies():
    trade = Settlement(quote_units(Decimal("1"), 10))
    assert usdt(trade.seller_units) == 10
    assert usdt(trade.creator_units) == Decimal("0.01")
    assert usdt(trade.buyer_units) == Decimal("10.01")
    # buyer_units = gross * 10010 — ровно как в market_book
    assert trade.buyer_units == trade.gross_micro * 10010


def test_fee_exactness_partial_fill_below_micro(tmp_path):
    engine = make_engine(tmp_path)
    seller, buyer = engine.register_user(VK_A), engine.register_user(VK_B)
    fund(engine, buyer, units=50 * 10**10)
    fund(engine, seller, vc=10)
    # price 1.000001, size 2 -> gross 2*1000001 микро; комиссия ниже микро
    engine.submit(seller, "sell", Decimal("1.000001"), 2)
    result = engine.submit(buyer, "buy", Decimal("2"), 2)
    assert result["filled"] == 2
    assert usdt(result["settled"]["seller_units"]) == Decimal("2.000002")
    assert usdt(result["settled"]["creator_units"]) == Decimal("0.002000002")
    assert result["settled"]["buyer_units"] == \
        result["settled"]["seller_units"] + result["settled"]["creator_units"]
    assert engine.audit()  # таблица балансов == журнал
    assert usdt(engine.system_accounts()[RESERVE_ACCOUNT]["usdt"]) == Decimal("0.002000002")


def test_split_fills_accrue_the_same_fee_once(tmp_path):
    engine = make_engine(tmp_path)
    maker, taker = engine.register_user(VK_A), engine.register_user(VK_B)
    price = Decimal("1.010001")
    fund(engine, maker, units=30 * 10**10)
    fund(engine, taker, vc=10)
    engine.submit(maker, "buy", price, 3)
    for _ in range(3):
        assert engine.submit(taker, "sell", Decimal("1"), 1)["filled"] == 1
    reserve = engine.system_accounts()
    assert reserve[RESERVE_ACCOUNT]["usdt"] == Settlement(quote_units(price, 3)).creator_units
    # покупатель на пассивной стороне заплатил buyer_units (с комиссией)
    assert engine.balances(maker)["usdt"] == 30 * 10**10 - \
        Settlement(quote_units(price, 3)).buyer_units


def test_min_price_one_and_grid(tmp_path):
    engine = make_engine(tmp_path)
    user = engine.register_user(VK_A)
    fund(engine, user, units=20 * 10**10, vc=10)
    for bad_price in ("0.999999", "1.0000005", "0", "-2", Decimal("nan"), "abc"):
        with pytest.raises(ValueError):
            engine.submit(user, "buy", bad_price, 1)
    for bad_size in (0, -1, 1.5, "3", True):
        with pytest.raises(ValueError):
            engine.submit(user, "buy", Decimal("2"), bad_size)
    with pytest.raises(ValueError):
        engine.submit(user, "hold", Decimal("2"), 1)
    # цена ровно 1 и шаг сетки — валидны
    assert engine.submit(user, "buy", Decimal("1"), 1)["order_id"] is not None


def test_reservation_includes_fee_and_cancel_frees_it(tmp_path):
    engine = make_engine(tmp_path)
    user = engine.register_user(VK_A)
    fund(engine, user, units=10 * 10**10, vc=10)
    result = engine.submit(user, "buy", Decimal("2"), 3)
    # бронь покупки = gross*10010 в единицах 1e-10 (цена*объём с комиссией)
    assert engine.reserved(user) == (0, Settlement(quote_units(Decimal("2"), 3)).buyer_units)
    with pytest.raises(ValueError, match="USDT"):
        engine.submit(user, "buy", Decimal("2"), 3)  # не хватает свободных с комиссией
    engine.submit(user, "sell", Decimal("5"), 8)
    assert engine.reserved(user)[0] == 8
    with pytest.raises(ValueError, match="VC"):
        engine.submit(user, "sell", Decimal("5"), 3)
    engine.cancel(user, result["order_id"])
    assert engine.reserved(user) == (8, 0)
    # после отмены освободившиеся USDT доступны
    assert engine.submit(user, "buy", Decimal("2"), 3)["filled"] == 0


def test_price_time_priority_fifo_within_level(tmp_path):
    engine = make_engine(tmp_path)
    first, second, taker = (engine.register_user(v) for v in (VK_A, VK_B, VK_C))
    fund(engine, first, vc=10)
    fund(engine, second, vc=10)
    fund(engine, taker, units=100 * 10**10)
    one = engine.submit(first, "sell", Decimal("2"), 5)["order_id"]
    two = engine.submit(second, "sell", Decimal("2"), 5)["order_id"]
    result = engine.submit(taker, "buy", Decimal("2"), 6)
    fills = [(f["order_id"], f["size"]) for f in result["fills"]]
    assert fills == [(one, 5), (two, 1)]  # FIFO: первая заявка вылита целиком
    # приоритет цены важнее времени: дешёвая заявка, поданная позже, первая
    third_user = engine.register_user("dd" * 976)
    fund(engine, third_user, vc=10)
    three = engine.submit(third_user, "sell", Decimal("1"), 2)["order_id"]
    engine.submit(second, "sell", Decimal("2"), 2)
    result = engine.submit(taker, "buy", Decimal("2"), 2)
    assert [f["order_id"] for f in result["fills"]] == [three]


def test_own_orders_cannot_cross(tmp_path):
    engine = make_engine(tmp_path)
    user = engine.register_user(VK_A)
    fund(engine, user, units=10 * 10**10, vc=10)
    engine.submit(user, "sell", Decimal("2"), 2)
    with pytest.raises(ValueError, match="собственной"):
        engine.submit(user, "buy", Decimal("2"), 1)
    engine.cancel(user, engine.open_orders(user)[0]["id"])
    # после отмены встречной — можно
    assert engine.submit(user, "buy", Decimal("2"), 1)["remaining"] == 1


def test_taker_gets_maker_price_and_cancel_unknown(tmp_path):
    engine = make_engine(tmp_path)
    maker, taker = engine.register_user(VK_A), engine.register_user(VK_B)
    fund(engine, maker, vc=5)
    fund(engine, taker, units=100 * 10**10)
    engine.submit(maker, "sell", Decimal("1"), 5)
    result = engine.submit(taker, "buy", Decimal("9"), 5)
    assert usdt(result["settled"]["seller_units"]) == 5  # платим по цене мейкера
    with pytest.raises(ValueError, match="не найдена"):
        engine.cancel(taker, 999999)
    with pytest.raises(ValueError):
        other = engine.register_user(VK_C)
        engine.cancel(other, result["fills"][0]["order_id"])  # чужую не отменить


def test_journal_recomputes_balances_and_conserves(tmp_path):
    engine = make_engine(tmp_path)
    alice, bob = engine.register_user(VK_A), engine.register_user(VK_B)
    fund(engine, alice, units=100 * 10**10)
    fund(engine, bob, vc=40)
    engine.reserve_add("usdt", 12345, note="стартовый капитал")
    engine.submit(bob, "sell", Decimal("3"), 10)
    engine.submit(alice, "buy", Decimal("3"), 6)
    engine.cancel(bob, engine.open_orders(bob)[0]["id"])
    wid = engine.request_withdrawal(alice, "usdt", int(Decimal("5").scaleb(10)), "1" * 32)
    engine.mark_withdrawal_sent(wid, "tx1")

    computed = engine.audit()  # сверка таблиц с журналом — бросит при расхождении
    assert set(computed) >= {str(alice), str(bob), RESERVE_ACCOUNT}
    users_usdt = engine.balances(alice)["usdt"] + engine.balances(bob)["usdt"]
    system = engine.system_accounts()
    # Σ пользователей + fee + reserve == пополнения − выводы + reserve_add
    assert users_usdt + system[FEE_ACCOUNT]["usdt"] + system[RESERVE_ACCOUNT]["usdt"] \
        == 100 * 10**10 - int(Decimal("5").scaleb(10)) + 12345
    assert engine.balances(alice)["vc"] + engine.balances(bob)["vc"] \
        + system[FEE_ACCOUNT]["vc"] + system[RESERVE_ACCOUNT]["vc"] == 40
    # журнал append-only: rev строго возрастают и не повторяются
    # (мутации без движения средств — отмена, выставление — тратят rev без строки)
    revs = [row["rev"] for row in engine.store.journal_rows()]
    assert revs == sorted(set(revs)) and all(r > 0 for r in revs)
    assert engine.store.book_rev() >= max(revs)


def test_reserve_is_fee_collector_and_never_spent(tmp_path):
    engine = make_engine(tmp_path, reserves={"vc": 0, "usdt": 0})
    seller, buyer = engine.register_user(VK_A), engine.register_user(VK_B)
    fund(engine, seller, vc=10)
    fund(engine, buyer, units=100 * 10**10)
    before = engine.system_accounts()[RESERVE_ACCOUNT]["usdt"]
    engine.submit(seller, "sell", Decimal("2"), 4)
    engine.submit(buyer, "buy", Decimal("2"), 4)
    after = engine.system_accounts()[RESERVE_ACCOUNT]["usdt"]
    assert after - before == Settlement(quote_units(Decimal("2"), 4)).creator_units
    kinds = {row["kind"] for row in engine.store.journal_rows()}
    assert "reserve" in kinds and "trade" in kinds
    wid = engine.request_withdrawal(buyer, "usdt", int(Decimal("1").scaleb(10)), "1" * 32)
    engine.mark_withdrawal_sent(wid, "hash")
    # ни ордера, ни выводы резерв не тратят — только пополнение
    assert engine.system_accounts()[RESERVE_ACCOUNT]["usdt"] == after
    with pytest.raises(ValueError):
        engine.reserve_add("usdt", 0)
    with pytest.raises(ValueError):
        engine.reserve_add("gold", 5)


def test_withdrawal_not_gated_by_reserve_and_usdt_granularity(tmp_path):
    engine = make_engine(tmp_path)  # резерв пустой — выводы не блокируются
    user = engine.register_user(VK_A)
    fund(engine, user, units=10 * 10**10)
    wid = engine.request_withdrawal(user, "usdt", 10**10, "1" * 32)
    assert engine.store.withdrawal(wid)["state"] == "queued"
    with pytest.raises(ValueError, match="0,000001"):
        engine.request_withdrawal(user, "usdt", USDT_RAW_STEP // 2, "1" * 32)
    with pytest.raises(ValueError, match="адрес"):
        engine.request_withdrawal(user, "vc", 1, "не-адрес")
    # баланс для вывода считается со снятой брони открытых заявок
    engine.submit(user, "buy", Decimal("2"), 1)   # бронь 2.002 USDT из 9 доступных
    with pytest.raises(ValueError):
        engine.request_withdrawal(user, "usdt", 8 * 10**10, "1" * 32)


def test_optimistic_revisions(tmp_path):
    engine = make_engine(tmp_path)
    alice, bob = engine.register_user(VK_A), engine.register_user(VK_B)
    fund(engine, alice, units=10 * 10**10)
    fund(engine, bob, vc=10)
    _, user_rev = engine.current_revisions(alice)
    book_rev, _ = engine.current_revisions()
    from exchange.store import StaleRevision
    with pytest.raises(StaleRevision):
        engine.submit(alice, "buy", Decimal("2"), 1, expected_book_rev=book_rev + 99)
    with pytest.raises(StaleRevision):
        engine.submit(alice, "buy", Decimal("2"), 1, expected_user_rev=user_rev + 5)
    fresh_book, _ = engine.current_revisions()
    engine.submit(alice, "buy", Decimal("2"), 1, expected_book_rev=fresh_book)


def test_fuzz_two_hundred_steps_invariants_hold(tmp_path):
    engine = make_engine(tmp_path)
    users = [engine.register_user(vk * 976) for vk in "abcdef"]
    deposits = {"vc": 0, "usdt": 0}
    rng = random.Random(20261208)
    for uid in users:
        vc, units = 50, 50 * 10**10
        fund(engine, uid, vc=vc, units=units)
        deposits["vc"] += vc
        deposits["usdt"] += units
    engine.reserve_add("usdt", 7777)
    engine.reserve_add("vc", 3)
    reserve_floor = engine.system_accounts()

    def snapshot():
        total_usdt = engine.system_accounts()[RESERVE_ACCOUNT]["usdt"] + \
            engine.system_accounts()[FEE_ACCOUNT]["usdt"]
        total_vc = engine.system_accounts()[RESERVE_ACCOUNT]["vc"] + \
            engine.system_accounts()[FEE_ACCOUNT]["vc"]
        for uid in users:
            balances = engine.balances(uid)
            total_usdt += balances["usdt"]
            total_vc += balances["vc"]
        return total_usdt, total_vc

    for _ in range(200):
        uid = rng.choice(users)
        action = rng.choice(["buy", "sell", "cancel", "withdraw"])
        try:
            if action == "buy":
                engine.submit(uid, "buy", rng.choice([1, 2, 3, 5, 8]), rng.randint(1, 6))
            elif action == "sell":
                engine.submit(uid, "sell", rng.choice([1, 2, 3, 5, 8]), rng.randint(1, 6))
            elif action == "cancel":
                orders = engine.open_orders(uid)
                if orders:
                    engine.cancel(uid, rng.choice(orders)["id"])
            else:
                amount = rng.choice([1, 2, 5])
                if rng.random() < 0.5:
                    engine.request_withdrawal(uid, "vc", amount, "a" * 64)
                else:
                    engine.request_withdrawal(uid, "usdt", amount * 10**10, "1" * 32)
        except ValueError:
            continue  # нехватка баланса/брони/адреса — штатный отказ
        # инварианты после каждой мутации
        engine.audit()                                # журнал == балансы
        reserve = engine.system_accounts()
        assert reserve[RESERVE_ACCOUNT]["usdt"] >= reserve_floor[RESERVE_ACCOUNT]["usdt"]
        assert reserve[RESERVE_ACCOUNT]["vc"] >= reserve_floor[RESERVE_ACCOUNT]["vc"]
        external_usdt = sum(w["amount"] for w in engine.store.all_withdrawals()
                            if w["asset"] == "usdt")
        external_vc = sum(w["amount"] for w in engine.store.all_withdrawals()
                          if w["asset"] == "vc")
        total_usdt, total_vc = snapshot()
        assert total_usdt == deposits["usdt"] - external_usdt + 7777
        assert total_vc == deposits["vc"] - external_vc + 3
