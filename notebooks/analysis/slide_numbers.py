"""Every number for the presentation, from one run, so they all line up.

Run from app/api:
    uv run --group research python ../../notebooks/analysis/slide_numbers.py

Reads the database, plus Alpaca's daily bars for the Thanksgiving closure
(read-only GET). Prints a run timestamp at the top: quote it with the numbers.
The spread comparison comes from rq2_spread.py, which should be run in the same
sitting.

    1. The weekend gap per stock    |p_close / p_open - 1| on market-settled trades
    2. Reserve coverage              trades whose ERR covered the true-up, by design
    3. Thanksgiving                  Wednesday's close to Friday's open, share and token
    4. Trade 46                      the single-trade story
"""

from __future__ import annotations

import datetime as dt
import sys
from decimal import Decimal

import pandas as pd

sys.path.insert(0, r"C:\Users\Yagnesh\Documents\Yagnum\app\api")
import alpaca  # noqa: E402
import db  # noqa: E402
from sqlalchemy import text  # noqa: E402

pd.set_option("display.width", 200)
pd.set_option("display.max_columns", 20)
ET = "America/New_York"
WED = dt.date(2026, 11, 25)
FRI = dt.date(2026, 11, 27)


def q(sql: str) -> pd.DataFrame:
    return pd.read_sql(text(sql), db.engine())


def trades() -> pd.DataFrame:
    w = q(
        """select id, symbol, side, qty, p_open, p_close, reserve, true_up, design, state, created_at
             from weekend_trades
            where settlement_mode = 'market' and state in ('settled', 'breached') and not simulated"""
    )
    for col in ("qty", "p_open", "p_close", "reserve", "true_up"):
        w[col] = pd.to_numeric(w[col])
    w["gap_pct"] = (w.p_close / w.p_open - 1).abs() * 100
    return w


def gaps(w: pd.DataFrame) -> None:
    print("\n== 1. How far prices moved between the weekend trade and the Monday fill")
    first, last = pd.to_datetime(w.created_at).min(), pd.to_datetime(w.created_at).max()
    print(f"trades {len(w)}, opened {first:%Y-%m-%d} to {last:%Y-%m-%d}")
    print(f"all: mean |move| {w.gap_pct.mean():.2f}%, median {w.gap_pct.median():.2f}%, max {w.gap_pct.max():.2f}%")
    table = (
        w.groupby("symbol")
        .agg(trades=("id", "size"), mean_move=("gap_pct", "mean"), max_move=("gap_pct", "max"))
        .query("trades >= 5")
        .sort_values("mean_move", ascending=False)
        .round(2)
    )
    print(table.to_string())


def coverage(w: pd.DataFrame) -> None:
    print("\n== 2. Did the reserve cover the move?")
    for design, d in [("all", w)] + list(w.groupby("design")):
        covered = (d.state == "settled").sum()
        print(f"{design}: covered {covered} of {len(d)} ({covered / len(d) * 100:.1f}%), breached {(d.state == 'breached').sum()}")
    breached = w[w.state == "breached"][["id", "symbol", "side", "design", "created_at"]]
    print(breached.to_string(index=False))


def thanksgiving() -> None:
    print("\n== 3. Thanksgiving: closed Thursday 11-26, half day Friday 11-27")
    tp = q(
        """select underlying, symbol, issuer, sampled_at, bid_usd, ask_usd, usd_price, ui_multiplier, market_price, market_open
             from token_prices
            where sampled_at between '2026-11-25 18:00' and '2026-11-27 23:59' and issuer = 'xstocks'
              and underlying is not null"""
    )
    tp["t"] = pd.to_datetime(tp.sampled_at).dt.tz_convert(ET)
    for col in ("bid_usd", "ask_usd", "usd_price", "ui_multiplier"):
        tp[col] = pd.to_numeric(tp[col])
    mult = tp.ui_multiplier.fillna(1)
    # Per-share mid where both quotes exist (ADR-032: raw-token quotes / multiplier), else the last swap.
    tp["px"] = ((tp.bid_usd + tp.ask_usd) / 2 / mult).where(tp.bid_usd.notna() & tp.ask_usd.notna(), tp.usd_price)
    closed = tp[(tp.t >= pd.Timestamp("2026-11-25 16:00", tz=ET)) & (tp.t < pd.Timestamp("2026-11-27 09:30", tz=ET))]
    print(f"recorder samples while closed: {closed.sampled_at.nunique()} runs, from {closed.t.min():%a %H:%M} to {closed.t.max():%a %H:%M} ET")

    rows = []
    for symbol in sorted(closed.underlying.unique()):
        try:
            daily = alpaca.bars(symbol, "1Day", 6)
        except alpaca.AlpacaError as exc:
            print(f"  {symbol}: bars unavailable ({exc.message})")
            continue
        by_day = {dt.date.fromisoformat(str(b["t"])[:10]): b for b in daily}
        if WED not in by_day or FRI not in by_day:
            continue
        wed_close, fri_open = Decimal(str(by_day[WED]["c"])), Decimal(str(by_day[FRI]["o"]))
        s = closed[closed.underlying == symbol].sort_values("t")
        if s.empty:
            continue
        token_last = Decimal(str(s.px.iloc[-1]))
        share_move = (fri_open / wed_close - 1) * 100
        token_move = (token_last / wed_close - 1) * 100
        rows.append(
            {
                "symbol": symbol,
                "wed_close": float(wed_close),
                "token_last_closed": round(float(token_last), 2),
                "token_at": f"{s.t.iloc[-1]:%a %H:%M}",
                "fri_open": float(fri_open),
                "share_move_pct": round(float(share_move), 2),
                "token_move_pct": round(float(token_move), 2),
            }
        )
    if not rows:
        print("  no Friday open bars yet")
        return
    r = pd.DataFrame(rows).sort_values("share_move_pct")
    print(r.to_string(index=False))
    print(
        f"stocks {len(r)}: share move Wed close -> Fri open median |{r.share_move_pct.abs().median():.2f}|%, "
        f"largest {r.share_move_pct.abs().max():.2f}% ({r.loc[r.share_move_pct.abs().idxmax(), 'symbol']}); "
        f"token direction matched the open on {((r.share_move_pct * r.token_move_pct) > 0).sum()} of {len(r)}"
    )


def trade_46() -> None:
    print("\n== 4. One real trade")
    t = q(
        """select id, symbol, side, qty, p_open, p_close, reserve, true_up, escrow_returned, design, created_at, settled_at
             from weekend_trades where id = 46"""
    ).iloc[0]
    move = Decimal(str(t.qty)) * (Decimal(str(t.p_close)) - Decimal(str(t.p_open)))
    print(
        f"#{t.id} {t.design}: {t.side} {Decimal(str(t.qty)).normalize()} {t.symbol} at {Decimal(str(t.p_open)):.2f} "
        f"on {pd.Timestamp(t.created_at).tz_convert(ET):%a %Y-%m-%d %H:%M} ET; filled {Decimal(str(t.p_close)):.2f} "
        f"on {pd.Timestamp(t.settled_at).tz_convert(ET):%a %Y-%m-%d %H:%M} ET"
    )
    print(f"move {move:.2f}; reserve {Decimal(str(t.reserve)):.2f}; true-up {Decimal(str(t.true_up)):.2f}; returned {Decimal(str(t.escrow_returned)):.2f}")


def main() -> None:
    print(f"run at {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC")
    w = trades()
    gaps(w)
    coverage(w)
    thanksgiving()
    trade_46()


if __name__ == "__main__":
    main()
