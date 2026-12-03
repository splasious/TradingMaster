"""52 Week High Breakout -- version 3 (running now) against version 4 (agreed
3 Dec), backtested over the stored daily candles of its 500 stocks.

Read-only. Run inside the backend container (the health check's
`week_high_backtest` input pipes it to `python -`). This repository and its
Actions log are public, so the log gets counts and percentages alone; the
rupee figures, the equity curves and every trade (stock names) go to the
PRIVATE Telegram chat only.

The 15:00 check is played on each day's stored candle: its close stands in
for the price at 15:00 and its high / low for the day's so far (the stored
day runs to 15:30, so this is close to, not exactly, what the check sees).
The rules are written out here, not imported: the server still runs
version 3.

  Version 3 (now): on each week's check day (its last trading day) --
     1. a stock bought at an earlier check whose week (its days so far)
        closes under its 10-week MA of (O+H+L+C)/4 is sold;
     2. then each stock whose close is above the highest high of the 52
        finished weeks before this one is bought, strongest (% over) first,
        while one of the 10 slots is free.
  Version 4 (agreed): every trading day --
     1. on the week's check day only: the MA exit, as version 3;
     2. the 2 holdings bought before today with the highest % profit, in
        profit only, are sold;
     3. then any holding with 5 trading days in its slot is sold;
     4. then breakouts over the 26 finished weeks before this one fill the
        free slots, strongest first; a stock sold today isn't bought back.
  Size: each buy 1/10 of the pool's equity (cash + holdings at the day's
     close), never more than the cash left; whole shares. Pool Rs 20 L.
  Charges: the app's own delivery estimate (trade_record.charge_breakdown),
     taken from the cash at each sale.

Three more columns split version 4's changes apart: "v3 26-wk" (version 3
on the 26-week high), "v4 52-wk" (version 4 on the 52-week high) and
"v4 no cap" (version 4 without the 5-day limit).
"""

import asyncio
import csv
import io
from datetime import date, datetime, time, timedelta, timezone
from itertools import pairwise

import httpx
from sqlalchemy import select

from app.core.config import get_settings
from app.core.time import as_aware_utc
from app.db.session import AsyncSessionLocal
from app.models.instrument import Instrument
from app.models.market_data import OhlcvCandle
from app.services.broker.zerodha_broker import IST
from app.services.notifications.telegram import send_telegram
from app.services.paper_trading.trade_record import charge_breakdown
from app.services.strategy.native_strategies.week_high_breakout_52 import STOCK_UNIVERSE

POOL = 2_000_000.0
SLOTS = 10
MA_WEEKS = 10
DECIDE_AT = time(15, 0)
MIN_STOCKS = 100  # a weekday with fewer stocks' candles stored isn't taken as a trading day
VARIANTS = {
    "v3 now": {"daily": False, "breakout": 52, "book": 0, "cap": None},
    "v3 26-wk": {"daily": False, "breakout": 26, "book": 0, "cap": None},
    "v4": {"daily": True, "breakout": 26, "book": 2, "cap": 5},
    "v4 52-wk": {"daily": True, "breakout": 52, "book": 2, "cap": 5},
    "v4 no cap": {"daily": True, "breakout": 26, "book": 2, "cap": None},
}
REASONS = {"ma_exit": "MA exit", "profit_booking": "Top-2 book", "max_hold": "5-day cap"}


def monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def typical(o: float, h: float, lo: float, c: float) -> float:
    return (o + h + lo + c) / 4


def prepare(days: list[dict]) -> dict[date, dict]:
    """A stock's daily bars (oldest first: day, open, high, low, close) as
    what a check on each day sees: its close, the highest high of the 26 and
    52 finished weeks before this week (None with fewer), and the 10-week MA
    of (O+H+L+C)/4 with this week's candle as of the day last (None with
    fewer than 9 finished weeks)."""
    finished: list[dict] = []
    week: dict | None = None
    cached: dict = {}
    out: dict[date, dict] = {}
    for bar in days:
        start = monday(bar["day"])
        if week is None or week["week"] != start:
            if week is not None:
                finished.append(week)
            week = {"week": start, "open": bar["open"], "high": bar["high"], "low": bar["low"], "close": bar["close"]}
            n = len(finished)
            cached = {
                26: max(w["high"] for w in finished[-26:]) if n >= 26 else None,
                52: max(w["high"] for w in finished[-52:]) if n >= 52 else None,
                "ma9": sum(typical(w["open"], w["high"], w["low"], w["close"]) for w in finished[-(MA_WEEKS - 1):])
                if n >= MA_WEEKS - 1 else None,
            }
        else:
            week["high"], week["low"], week["close"] = max(week["high"], bar["high"]), min(week["low"], bar["low"]), bar["close"]
        ma = None
        if cached["ma9"] is not None:
            ma = (cached["ma9"] + typical(week["open"], week["high"], week["low"], week["close"])) / MA_WEEKS
        out[bar["day"]] = {"close": bar["close"], 26: cached[26], 52: cached[52], "ma": ma}
    return out


def trading_days(stocks: dict[str, dict[date, dict]]) -> list[date]:
    count: dict[date, int] = {}
    for by_day in stocks.values():
        for d in by_day:
            count[d] = count.get(d, 0) + 1
    return sorted(d for d, n in count.items() if d.weekday() < 5 and n >= MIN_STOCKS)


def check_days(days: list[date], today: date) -> set[date]:
    """Each finished week's last trading day -- the week's check (its Friday,
    or the day before it on an NSE holiday). This week, still running, has
    none yet."""
    last: dict[date, date] = {}
    for d in days:
        last[monday(d)] = d
    return {d for week, d in last.items() if week + timedelta(days=4) < today}


def _charges(quantity: int, entry: float, exit_: float, opened: date, closed: date) -> float:
    leg = {"exchange": "NSE", "instrument_type": "equity", "side": "long", "quantity": quantity,
           "entry_price": entry, "exit_price": exit_}
    breakdown = charge_breakdown([leg], datetime.combine(opened, DECIDE_AT, tzinfo=IST), datetime.combine(closed, DECIDE_AT, tzinfo=IST))
    return breakdown["total"] if breakdown else 0.0


def simulate(stocks: dict[str, dict[date, dict]], days: list[date], weekly: set[date], rules: dict, charges=_charges) -> dict:
    """Play one set of rules over `days`. Returns the trades (closed ones
    with exit_day, still open ones marked at their last close with
    exit_day None), the breakouts passed over for want of a slot or cash,
    and the equity at each day's close."""
    cash = POOL
    held: dict[str, dict] = {}
    last_close: dict[str, float] = {}
    trades: list[dict] = []
    passed = 0
    curve: list[tuple[date, float]] = []
    for i, d in enumerate(days):
        for symbol in held:
            bar = stocks[symbol].get(d)
            if bar is not None:
                last_close[symbol] = bar["close"]
        is_check = d in weekly
        if rules["daily"] or is_check:
            sold_today: set[str] = set()

            def sell(symbol: str, price: float, reason: str, i: int = i, d: date = d, sold_today: set = sold_today) -> None:
                nonlocal cash
                h = held.pop(symbol)
                cost = charges(h["quantity"], h["entry"], price, h["day"], d)
                gross = (price - h["entry"]) * h["quantity"]
                cash += price * h["quantity"] - cost
                sold_today.add(symbol)
                trades.append({**h, "exit_day": d, "exit": price, "reason": reason, "held": i - h["index"], "gross": gross,
                               "charges": cost, "net": gross - cost, "ret_pct": (gross - cost) / (h["entry"] * h["quantity"]) * 100})

            if is_check:  # 1. the MA exit, a stock bought at an earlier check
                for symbol, h in list(held.items()):
                    bar = stocks[symbol].get(d)
                    if bar is not None and h["day"] < d and bar["ma"] is not None and bar["close"] < bar["ma"]:
                        sell(symbol, bar["close"], "ma_exit")
            if rules["book"]:  # 2. the top `book` by % profit, in profit, bought before today
                gains = sorted(((stocks[s][d]["close"] / h["entry"] - 1) * 100, s) for s, h in held.items()
                               if h["day"] < d and d in stocks[s])
                for pct, symbol in [g for g in reversed(gains) if g[0] > 0][:rules["book"]]:
                    sell(symbol, stocks[symbol][d]["close"], "profit_booking")
            if rules["cap"]:  # 3. the trading days in its slot
                for symbol, h in list(held.items()):
                    if d in stocks[symbol] and i - h["index"] >= rules["cap"]:
                        sell(symbol, stocks[symbol][d]["close"], "max_hold")
            found = []  # 4. the breakouts, strongest first
            for symbol, by_day in stocks.items():
                bar = by_day.get(d)
                if bar is None or symbol in held or symbol in sold_today:
                    continue
                high = bar[rules["breakout"]]
                if high is not None and bar["close"] > high > 0:
                    found.append(((bar["close"] / high - 1) * 100, symbol))
            found.sort(key=lambda x: (-x[0], x[1]))
            equity = cash + sum(h["quantity"] * last_close[s] for s, h in held.items())
            for pct, symbol in found:
                price = stocks[symbol][d]["close"]
                quantity = int(min(equity / SLOTS, cash) / price) if len(held) < SLOTS else 0
                if quantity <= 0:
                    passed += 1
                    continue
                cash -= price * quantity
                held[symbol] = {"symbol": symbol, "day": d, "index": i, "entry": price, "quantity": quantity, "breakout_pct": pct}
                last_close[symbol] = price
        curve.append((d, cash + sum(h["quantity"] * last_close[s] for s, h in held.items())))
    for symbol, h in held.items():
        price = last_close[symbol]
        gross = (price - h["entry"]) * h["quantity"]
        trades.append({**h, "exit_day": None, "exit": price, "reason": "open", "held": len(days) - 1 - h["index"], "gross": gross,
                       "charges": 0.0, "net": gross, "ret_pct": (price / h["entry"] - 1) * 100})
    return {"trades": trades, "passed": passed, "curve": curve}


def stats(result: dict) -> dict:
    curve = result["curve"]
    closed = [t for t in result["trades"] if t["exit_day"] is not None]
    wins = [t for t in closed if t["net"] > 0]
    losses = [t for t in closed if t["net"] <= 0]
    end = curve[-1][1] if curve else POOL
    years = max((curve[-1][0] - curve[0][0]).days / 365.25, 1 / 365.25) if curve else 1.0
    peak, worst = POOL, 0.0
    for _, equity in curve:
        peak = max(peak, equity)
        worst = min(worst, equity / peak - 1)
    held = sorted(t["held"] for t in closed)
    loss_sum = -sum(t["net"] for t in losses)
    year_end: dict[int, float] = {}
    for d, equity in curve:
        year_end[d.year] = equity  # each year's last close
    by_year, before = {}, POOL
    for year, equity in sorted(year_end.items()):
        by_year[str(year)] = (equity / before - 1) * 100
        before = equity
    return {
        "return": (end / POOL - 1) * 100, "cagr": ((end / POOL) ** (1 / years) - 1) * 100 if end > 0 else None,
        "drawdown": worst * 100, "end": end, "net": end - POOL,
        "closed": len(closed), "open": len(result["trades"]) - len(closed), "passed": result["passed"],
        "win": len(wins) / len(closed) * 100 if closed else None,
        "avg": sum(t["ret_pct"] for t in closed) / len(closed) if closed else None,
        "avg_win": sum(t["ret_pct"] for t in wins) / len(wins) if wins else None,
        "avg_loss": sum(t["ret_pct"] for t in losses) / len(losses) if losses else None,
        "pf": sum(t["net"] for t in wins) / loss_sum if loss_sum > 0 else None,
        "held": held[len(held) // 2] if held else None,
        "charges": sum(t["charges"] for t in closed), "charges_pct": sum(t["charges"] for t in closed) / POOL * 100,
        **{f"by_{reason}": sum(1 for t in closed if t["reason"] == reason) for reason in REASONS},
        "years": by_year,
    }


def table(results: dict[str, dict], nifty: dict | None, rupees: bool) -> str:
    st = {name: stats(r) for name, r in results.items()}
    cols = list(st)

    def row(label: str, key: str, fmt) -> str:
        return f"{label:<12}" + "".join(f"{'-' if st[c][key] is None else fmt(st[c][key]):>11}" for c in cols)

    lines = [f"{'':<12}" + "".join(f"{c:>11}" for c in cols)]
    lines += [
        row("Return", "return", lambda v: f"{v:+.1f}%"),
        row("A year", "cagr", lambda v: f"{v:+.1f}%"),
        row("Max drawdn", "drawdown", lambda v: f"{v:.1f}%"),
    ]
    if rupees:
        lines += [row("Net P&L", "net", lambda v: f"{v / 1e5:+,.2f} L"), row("Charges", "charges", lambda v: f"{-v / 1e5:,.2f} L")]
    else:
        lines.append(row("Charges", "charges_pct", lambda v: f"{-v:.1f}%"))
    lines += [
        "",
        row("Trades", "closed", lambda v: f"{v:,}"),
        row("Open now", "open", lambda v: f"{v:,}"),
        row("Passed over", "passed", lambda v: f"{v:,}"),
        row("Win rate", "win", lambda v: f"{v:.1f}%"),
        row("Avg trade", "avg", lambda v: f"{v:+.2f}%"),
        row("Avg win", "avg_win", lambda v: f"{v:+.2f}%"),
        row("Avg loss", "avg_loss", lambda v: f"{v:+.2f}%"),
        row("Profit fact", "pf", lambda v: f"{v:.2f}"),
        row("Held, days", "held", lambda v: f"{v}"),
        "",
        "Exits",
        *(row(f"  {label}", f"by_{reason}", lambda v: f"{v:,}") for reason, label in REASONS.items()),
        "",
        "By year",
    ]
    for year in sorted({y for c in cols for y in st[c]["years"]}):
        lines.append(f"  {year:<10}" + "".join(f"{st[c]['years'][year]:>+10.1f}%" if year in st[c]["years"] else f"{'-':>11}"
                                              for c in cols))
    if nifty:
        lines += ["", f"NIFTY 50 held: {nifty['return']:+.1f}%, max drawdown {nifty['drawdown']:.1f}%"]
    return "\n".join(lines)


def equity_chart(results: dict[str, dict], nifty_curve: list[tuple[date, float]] | None) -> bytes | None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(9, 4.8), dpi=150)
    colors = ("#6b7280", "#a78bfa", "#2563eb", "#16a34a", "#d97706")
    for (name, result), color in zip(results.items(), colors, strict=False):
        if result["curve"]:
            ax.plot([d for d, _ in result["curve"]], [e / 1e5 for _, e in result["curve"]], color=color,
                    linewidth=2.0 if name == "v4" else 1.2, label=name)
    if nifty_curve:
        ax.plot([d for d, _ in nifty_curve], [e / 1e5 for _, e in nifty_curve], color="#111827", linewidth=1.0, linestyle="--",
                label="NIFTY 50 held")
    ax.axhline(POOL / 1e5, color="#9ca3af", linewidth=0.8)
    ax.set_title("52 Week High Breakout - version 3 against version 4: equity (Rs lakh), Rs 20 L pool", fontsize=9)
    ax.legend(fontsize=8)
    ax.grid(alpha=0.25)
    fig.autofmt_xdate()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight")
    plt.close(fig)
    return buf.getvalue()


def trades_csv(results: dict[str, dict]) -> bytes:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["variant", "symbol", "breakout_pct", "entry_day", "entry_price", "quantity", "exit_day", "exit_price", "reason",
                "trading_days_held", "return_pct", "gross_pnl", "charges", "net_pnl"])
    for name, result in results.items():
        for t in sorted(result["trades"], key=lambda t: (t["day"], t["symbol"])):
            w.writerow([name, t["symbol"], f"{t['breakout_pct']:.2f}", t["day"].isoformat(), f"{t['entry']:.2f}", t["quantity"],
                        t["exit_day"].isoformat() if t["exit_day"] else "open", f"{t['exit']:.2f}", t["reason"], t["held"],
                        f"{t['ret_pct']:.2f}", f"{t['gross']:.2f}", f"{t['charges']:.2f}", f"{t['net']:.2f}"])
    return out.getvalue().encode()


async def send_csv(data: bytes, filename: str, caption: str) -> bool:
    settings = get_settings()
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        return False
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(
            f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendDocument",
            data={"chat_id": settings.telegram_chat_id, "caption": caption},
            files={"document": (filename, data, "text/csv")},
        )
    return resp.status_code == 200


async def load_days(db, instrument_ids: list, today: date) -> dict:
    """Every stored daily candle before `today` for these instruments, by
    instrument, oldest first, one a day."""
    rows = await db.execute(
        select(OhlcvCandle.instrument_id, OhlcvCandle.ts, OhlcvCandle.open, OhlcvCandle.high, OhlcvCandle.low, OhlcvCandle.close)
        .where(OhlcvCandle.instrument_id.in_(instrument_ids), OhlcvCandle.timeframe == "1d")
        .order_by(OhlcvCandle.instrument_id, OhlcvCandle.ts)
    )
    out: dict = {}
    for instrument_id, ts, o, h, lo, c in rows:
        day = as_aware_utc(ts).astimezone(IST).date()
        bars = out.setdefault(instrument_id, [])
        if day >= today or None in (o, h, lo, c) or (bars and bars[-1]["day"] == day) or float(c) <= 0:
            continue
        bars.append({"day": day, "open": float(o), "high": float(h), "low": float(lo), "close": float(c)})
    return out


def nifty_held(bars: list[dict], days: list[date]) -> tuple[dict | None, list[tuple[date, float]]]:
    closes = {b["day"]: b["close"] for b in bars}
    series = [(d, closes[d]) for d in days if d in closes]
    if len(series) < 2:
        return None, []
    first = series[0][1]
    curve = [(d, POOL * c / first) for d, c in series]
    peak, worst = POOL, 0.0
    for _, e in curve:
        peak = max(peak, e)
        worst = min(worst, e / peak - 1)
    return {"return": (curve[-1][1] / POOL - 1) * 100, "drawdown": worst * 100}, curve


async def main() -> None:
    today = datetime.now(timezone.utc).astimezone(IST).date()
    async with AsyncSessionLocal() as db:
        universe = (
            await db.execute(select(Instrument).where(Instrument.exchange == "NSE", Instrument.symbol.in_(STOCK_UNIVERSE)))
        ).scalars().all()
        nifty = (await db.execute(select(Instrument).where(Instrument.symbol == "NIFTY 50"))).scalars().first()
        nifty_bars = (await load_days(db, [nifty.id], today)).get(nifty.id, []) if nifty else []
        stocks, first_day, gaps = {}, None, 0
        for instrument in universe:  # one stock at a time: only what the checks read is kept
            bars = (await load_days(db, [instrument.id], today)).get(instrument.id)
            if not bars:
                continue
            stocks[instrument.symbol] = prepare(bars)
            first_day = min(first_day or bars[0]["day"], bars[0]["day"])
            gaps += sum(1 for a, b in pairwise(bars) if b["open"] < 0.65 * a["close"])
    days = trading_days(stocks)
    if not days:
        print("week high backtest: no daily candles stored")
        return
    start = monday(days[0]) + timedelta(weeks=53)  # 52 finished weeks before the first check, for the 52-week columns
    days = [d for d in days if d >= start]
    if not days:
        print(f"week high backtest: under 53 weeks of daily candles (from {first_day})")
        return
    weekly = check_days(days, today)
    results = {name: simulate(stocks, days, weekly, rules) for name, rules in VARIANTS.items()}
    nifty_stats, nifty_curve = nifty_held(nifty_bars, days)

    head = [
        f"Range  {days[0]:%d %b %Y} - {days[-1]:%d %b %Y}: {len(days)} trading days, {len(weekly)} weekly checks",
        f"Stocks {len(stocks)} of {len(STOCK_UNIVERSE)} with daily candles; {gaps} daily opens 35%+ under the close before",
        "(a split or bonus the stored candles may not be adjusted for).",
        "Each day's close stands in for the price at 15:00. 10 slots, each 1/10 of equity. Delivery charges included.",
        "",
    ]
    public = "\n".join(head) + table(results, nifty_stats, rupees=False)
    private = "\n".join(head) + table(results, nifty_stats, rupees=True)
    await send_telegram("52 Week High Breakout · version 3 (now) against version 4 (agreed): backtest, Rs 20 L pool", private,
                        photo=equity_chart(results, nifty_curve))
    sent = await send_csv(trades_csv(results), f"week_high_v3_v4_backtest_{today:%Y%m%d}.csv",
                          "52 Week High Breakout backtest: every trade, each version")
    print(public)
    print()
    print(f"Rupee figures, the equity chart and every trade (CSV {'sent' if sent else 'NOT sent'}) are in the private Telegram chat.")


if __name__ == "__main__":
    asyncio.run(main())
