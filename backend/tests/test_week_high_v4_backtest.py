"""The 52 Week High Breakout backtest (scripts/week_high_v4_backtest.py, 3 Dec):
its own copy of the rules -- version 3's weekly check, version 4's daily
booking of the top 2, the 5-day cap, the 26-week breakout -- on a few
made-up stocks."""

import importlib.util
import pathlib
from datetime import date, timedelta

import pytest

spec = importlib.util.spec_from_file_location("week_high_v4_backtest", pathlib.Path(__file__).parent.parent / "scripts/week_high_v4_backtest.py")
bt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bt)

START = date(2025, 1, 6)  # a Monday


def weekdays(n_weeks: int) -> list[date]:
    return [START + timedelta(weeks=w, days=k) for w in range(n_weeks) for k in range(5)]


def flat(days: list[date], price: float = 100.0) -> list[dict]:
    return [{"day": d, "open": price, "high": price + 1, "low": price - 1, "close": price} for d in days]


def no_charges(*_):
    return 0.0


def test_a_day_sees_the_finished_weeks_highs_and_its_week_so_far_in_the_ma():
    days = weekdays(60)
    bars = flat(days)
    bars[0]["high"] = 150.0  # week 1: inside the 52 weeks before week 53, not the 26
    out = bt.prepare(bars)
    week53 = START + timedelta(weeks=52)
    assert out[week53][52] == 150.0 and out[week53][26] == 101.0
    assert out[START + timedelta(weeks=25)][26] is None  # 25 finished weeks only
    assert out[START + timedelta(weeks=26)][26] == 150.0  # all 26 before it, week 1's included
    # the MA: 9 finished weeks' (100+101+99+100)/4 = 100, this week's so far with a close at 110 and a high of 111
    bars[-1].update(close=110.0, high=111.0)
    last = bt.prepare(bars)[days[-1]]
    assert last["ma"] == pytest.approx((9 * 100 + (100 + 111 + 99 + 110) / 4) / 10)


def market(n_weeks: int, moves: dict[str, dict[int, float]]) -> tuple[dict, list[date]]:
    """Flat stocks at 100; `moves`: symbol -> {day number: close from then on}."""
    days = weekdays(n_weeks)
    stocks = {}
    for symbol, steps in moves.items():
        price, bars = 100.0, []
        for i, d in enumerate(days):
            price = steps.get(i, price)
            bars.append({"day": d, "open": price, "high": price + 0.5, "low": price - 0.5, "close": price})
        stocks[symbol] = bt.prepare(bars)
    return stocks, days


def run(stocks, days, rules, from_week: int = 53):
    play = [d for d in days if d >= START + timedelta(weeks=from_week)]
    weekly = bt.check_days(play, days[-1] + timedelta(weeks=2))
    return bt.simulate(stocks, play, weekly, rules, charges=no_charges)


def test_version_3_buys_on_the_weeks_check_day_only_and_sells_under_the_ma():
    # A breaks out on Tuesday of week 53 (counting from 0; day 266) and drops to 90 on week 56's Monday (day 280).
    stocks, days = market(58, {"A": {266: 120.0, 280: 90.0}})
    result = run(stocks, days, bt.VARIANTS["v3 now"])
    [trade] = result["trades"]
    assert trade["day"] == days[269]  # that week's Friday, not the Tuesday
    assert (trade["reason"], trade["exit_day"]) == ("ma_exit", days[284])  # week 56's Friday: its week under the 10-week MA
    assert trade["quantity"] == int(bt.POOL / 10 / 120.0)


def test_version_4_books_the_top_2_in_profit_and_caps_the_rest_at_5_days():
    # Day 265 (Monday of week 53): A, B, C, D break out at 101.5-104; next day A +10%, B +5%, C +1%, D down 0.6% (still over its MA).
    moves = {"A": {265: 104.0, 266: 114.4}, "B": {265: 103.0, 266: 108.15}, "C": {265: 102.0, 266: 103.02},
             "D": {265: 101.5, 266: 100.9}}
    stocks, days = market(58, moves)
    result = run(stocks, days, bt.VARIANTS["v4"])
    by: dict = {}
    for t in result["trades"]:  # closed in the order sold: each stock's first trade first
        by.setdefault(t["symbol"], t)
    assert all(by[s]["day"] == days[265] for s in moves)
    assert {s for s, t in by.items() if t["exit_day"] == days[266]} == {"A", "B"}  # the 2 with the highest % profit
    assert by["A"]["reason"] == by["B"]["reason"] == "profit_booking"
    # C is the only one in profit on day 267 (the next day) -- booked; D never is: out at the 5-day cap
    assert (by["C"]["reason"], by["C"]["exit_day"]) == ("profit_booking", days[267])
    assert (by["D"]["reason"], by["D"]["exit_day"], by["D"]["held"]) == ("max_hold", days[270], 5)
    # A and B, still above their 26-week high, aren't bought back the day they're sold -- but are the day after
    rebought = sorted(t["day"] for t in result["trades"] if t["symbol"] == "A")
    assert rebought[:2] == [days[265], days[267]]


def test_the_52_and_26_week_columns_differ_only_in_the_high():
    # E: a high of 130 in week 9 -- inside the 52 weeks before week 53, not the 26; it closes at 120 from week 53
    days = weekdays(58)
    bars = flat(days)
    bars[47]["high"] = 130.0
    for bar in bars[265:]:
        bar.update(open=120.0, high=120.5, low=119.5, close=120.0)
    stocks = {"E": bt.prepare(bars)}
    assert run(stocks, days, bt.VARIANTS["v4 52-wk"])["trades"] == []
    assert run(stocks, days, bt.VARIANTS["v4"])["trades"][0]["day"] == days[265]


def test_buys_are_sized_off_equity_and_capped_by_the_slots():
    stocks, days = market(54, {f"S{k:02d}": {265: 100.0 + k + 2} for k in range(12)})
    result = run(stocks, days, bt.VARIANTS["v3 now"])
    assert len(result["trades"]) == 10 and result["passed"] == 2
    assert {t["symbol"] for t in result["trades"]} == {f"S{k:02d}" for k in range(2, 12)}  # strongest first
    assert result["curve"][-1][1] == pytest.approx(bt.POOL)  # all flat since: nothing made or lost
