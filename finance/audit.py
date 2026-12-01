"""Terminal spending audit: burn rate, top merchants, convenience creep, subscriptions.

Usage:
  python audit.py                  # as of today
  python audit.py --as-of 2026-06-30
  python audit.py --no-refresh     # skip re-running recurring detection (read-only)
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

import pandas as pd

import analytics
import db
from config import load_rules

WIDTH = 78


def money(v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "-"
    return f"${v:,.2f}" if v >= 0 else f"-${-v:,.2f}"


def pct(v) -> str:
    if v is None or pd.isna(v):
        return "-"
    return f"{v:+.1f}%"


def header(title: str) -> None:
    print()
    print(title.upper())
    print("=" * WIDTH)


def table(df: pd.DataFrame, columns: list[tuple[str, str, callable]], empty: str = "  (none)") -> None:
    """columns: (df column, heading, formatter)."""
    if df.empty:
        print(empty)
        return
    cells = [[fmt(row[col]) for col, _, fmt in columns] for _, row in df.iterrows()]
    heads = [h for _, h, _ in columns]
    widths = [max(len(h), *(len(r[i]) for r in cells)) for i, h in enumerate(heads)]
    numeric = [any(c[i][:1] in "$-+0123456789" for c in cells) and i > 0 for i in range(len(heads))]

    def line(vals):
        return "  " + "  ".join(v.rjust(w) if numeric[i] else v.ljust(w) for i, (v, w) in enumerate(zip(vals, widths)))

    print(line(heads))
    print("  " + "  ".join("-" * w for w in widths))
    for r in cells:
        print(line(r))


def day(v) -> str:
    return "-" if v is None or pd.isna(v) else str(v)[:10]


def trunc(n: int):
    return lambda v: (str(v)[: n - 1] + "…") if v is not None and len(str(v)) > n else ("" if v is None else str(v))


def run(as_of: date, refresh: bool) -> None:
    rules = load_rules()
    with db.session(read_only=not refresh) as con:
        if refresh:
            analytics.refresh_recurring(con, as_of)
        lo, hi, n = analytics.data_range(con)
        if not n:
            print("No transactions yet. Run `python sync.py` or `python import_csv.py` first.")
            return
        burn90 = analytics.monthly_burn(con, 90, as_of)
        burn365 = analytics.monthly_burn(con, 365, as_of)
        top90 = analytics.top_merchants(con, 90, 15, as_of)
        top365 = analytics.top_merchants(con, 365, 15, as_of)
        creep = analytics.convenience_creep(con, rules, 90, as_of)
        subs = analytics.recurring_table(con, active_only=True)
        hikes = analytics.price_increases(con)
        pending = con.execute(
            "SELECT count(*) FROM transactions WHERE category IS NULL AND kind IN ('expense','refund')"
        ).fetchall()[0][0]
        excluded = con.execute(
            """SELECT kind, count(*) n, round(sum(abs(CAST(amount AS DOUBLE))), 2) amt FROM transactions
               WHERE kind IN ('payment','transfer') AND posted_date > ?::DATE - INTERVAL 90 DAY
               GROUP BY kind""", [as_of]).df()

    print(f"SPENDING AUDIT  as of {as_of}   data: {lo} .. {hi}  ({n:,} transactions)")
    if (as_of - lo).days < 365:
        print(f"  note: only {(as_of - lo).days} days of history -- backfill CSVs for full 12-month figures.")
    if pending:
        print(f"  note: {pending} spending transactions are uncategorized (run `python categorizer.py`).")

    header("Monthly burn rate")
    burn = burn90.merge(burn365, on="spend_type", how="outer", suffixes=("_90", "_365")).fillna(0)
    total = pd.DataFrame([{"spend_type": "TOTAL", **burn.drop(columns="spend_type").sum().to_dict()}])
    burn = pd.concat([burn.sort_values("per_month_90", ascending=False), total], ignore_index=True)
    table(burn, [("spend_type", "Spend type", str), ("per_month_90", "/mo (90d)", money),
                 ("per_month_365", "/mo (12m)", money), ("total_90", "90d total", money)])
    if not excluded.empty:
        parts = ", ".join(f"{r.n} {r.kind}s ({money(r.amt)})" for r in excluded.itertuples())
        print(f"  excluded from spend (last 90d): {parts}")

    for label, df in (("Top 15 merchants -- last 90 days", top90), ("Top 15 merchants -- last 12 months", top365)):
        header(label)
        table(df, [("merchant", "Merchant", trunc(28)), ("category", "Category", trunc(22)),
                   ("charges", "#", str), ("spend", "Spend", money)])

    header("Convenience creep (last 90d vs prior 90d)")
    table(creep, [("bucket", "Bucket", str), ("charges", "#", lambda v: str(int(v))),
                  ("per_week", "/week", lambda v: f"{v:.1f}"), ("avg_ticket", "Avg", money),
                  ("spend", "90d spend", money), ("change_pct", "vs prior", pct),
                  ("annualized", "Annualized", money)])

    header("Recurring subscriptions & bills")
    table(subs, [("merchant_clean", "Merchant", trunc(26)), ("cadence", "Cadence", str),
                 ("last_amount", "Amount", money), ("annualized_cost", "Per year", money),
                 ("last_date", "Last", day), ("next_expected", "Next", day),
                 ("price_change_pct", "Δ price", pct)])
    if not subs.empty:
        print(f"  {len(subs)} active recurring charges = {money(subs.annualized_cost.sum())}/yr "
              f"({money(subs.annualized_cost.sum() / 12)}/mo)")

    header("Price increases")
    table(hikes, [("merchant_clean", "Merchant", trunc(26)), ("first_amount", "First seen", money),
                  ("prev_amount", "Prev", money), ("last_amount", "Now", money),
                  ("price_change_pct", "vs prev", pct), ("change_since_first_pct", "vs first", pct),
                  ("first_date", "Since", day)], empty="  (no increases detected)")
    print()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    ap.add_argument("--no-refresh", action="store_true", help="don't rebuild recurring detection (opens DB read-only)")
    args = ap.parse_args(argv)
    run(args.as_of, refresh=not args.no_refresh)
    return 0


if __name__ == "__main__":
    sys.exit(main())
