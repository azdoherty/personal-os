"""SQL analytics shared by audit.py (terminal) and app.py (dashboard).

All spend figures are *net* spending: kind IN ('expense', 'refund'), so refunds offset
purchases and card payments / transfers / income never count.
"""

from __future__ import annotations

from datetime import date, timedelta

import duckdb
import pandas as pd

from config import Rules, load_rules

SPEND = "kind IN ('expense', 'refund')"
DAYS_PER_MONTH = 30.44

# cadence -> (median-gap range, nominal days, per-gap tolerance, min charges, max amount dispersion)
# Dispersion = median |amount - median| / median. Weekly is strict so habitual shopping
# (groceries, gas) is not mistaken for a subscription; monthly tolerates variable utility bills.
CADENCES = {
    "weekly":    ((5, 9),     7.0,    2,  4, 0.08),
    "monthly":   ((26, 35),   30.44,  5,  3, 0.25),
    "quarterly": ((84, 97),   91.31,  10, 3, 0.25),
    "annual":    ((350, 380), 365.25, 20, 2, 0.25),
}
MIN_GAP_CONSISTENCY = 0.6   # share of gaps that must sit within tolerance of the cadence
STABLE_PRICE = 0.10         # below this dispersion, annualize the latest price (not the median)


def _as_of(as_of: date | None) -> date:
    return as_of or date.today()


def _dates(df: pd.DataFrame, *cols: str) -> pd.DataFrame:
    """DuckDB DATE -> pandas datetime64; convert back to plain dates for display."""
    for c in cols:
        if c in df and not df.empty:
            df[c] = pd.to_datetime(df[c]).dt.date
    return df


# --------------------------------------------------------------------------- recurring

def detect_recurring(con: duckdb.DuckDBPyConnection, as_of: date | None = None, lookback_days: int = 800) -> pd.DataFrame:
    """Find merchants billing on a ~7 / ~30 / ~91 / ~365 day rhythm using window functions."""
    as_of = _as_of(as_of)
    cadence_case = "\n".join(
        f"WHEN med_gap BETWEEN {lo} AND {hi} THEN '{name}'" for name, ((lo, hi), *_rest) in CADENCES.items()
    )
    nominal_case = "\n".join(f"WHEN '{n}' THEN {c[1]}" for n, c in CADENCES.items())
    tol_case = "\n".join(f"WHEN '{n}' THEN {c[2]}" for n, c in CADENCES.items())
    min_case = "\n".join(f"WHEN '{n}' THEN {c[3]}" for n, c in CADENCES.items())
    disp_case = "\n".join(f"WHEN '{n}' THEN {c[4]}" for n, c in CADENCES.items())
    sql = f"""
    WITH charges AS (            -- one point per merchant per day
        SELECT merchant_clean, posted_date,
               CAST(sum(amount) AS DOUBLE) AS amt,
               mode(category) AS category
        FROM transactions
        WHERE kind = 'expense' AND merchant_clean IS NOT NULL
          AND posted_date > ?::DATE - INTERVAL ({lookback_days}) DAY
          AND posted_date <= ?::DATE
        GROUP BY ALL
    ),
    series AS (
        SELECT *,
               date_diff('day', lag(posted_date) OVER w, posted_date) AS gap,
               row_number() OVER (PARTITION BY merchant_clean ORDER BY posted_date DESC) AS rn_desc
        FROM charges
        WINDOW w AS (PARTITION BY merchant_clean ORDER BY posted_date)
    ),
    per_merchant AS (
        SELECT merchant_clean,
               count(*)                         AS charge_count,
               median(gap)                      AS med_gap,
               min(posted_date)                 AS first_date,
               max(posted_date)                 AS last_date,
               median(amt)                      AS med_amt,
               arg_max(amt, posted_date)        AS last_amount,
               arg_min(amt, posted_date)        AS first_amount,
               max(CASE WHEN rn_desc = 2 THEN amt END) AS prev_amount,
               mode(category)                   AS category
        FROM series
        GROUP BY merchant_clean
        HAVING count(*) >= 2
    ),
    classified AS (
        SELECT *,
               CASE {cadence_case} END AS cadence
        FROM per_merchant
    ),
    nominal AS (
        SELECT *,
               CASE cadence {nominal_case} END AS cadence_days,
               CASE cadence {tol_case} END AS tolerance,
               CASE cadence {min_case} END AS min_charges,
               CASE cadence {disp_case} END AS max_dispersion
        FROM classified
        WHERE cadence IS NOT NULL
    ),
    consistency AS (
        SELECT n.merchant_clean,
               avg(CASE WHEN abs(s.gap - n.cadence_days) <= n.tolerance THEN 1.0 ELSE 0.0 END)
                   FILTER (WHERE s.gap IS NOT NULL)              AS gap_consistency,
               median(abs(s.amt - n.med_amt))                    AS amount_mad
        FROM nominal n JOIN series s USING (merchant_clean)
        GROUP BY n.merchant_clean
    ),
    scored AS (
        SELECT n.*, c.gap_consistency, c.amount_mad / nullif(n.med_amt, 0) AS amount_dispersion
        FROM nominal n JOIN consistency c USING (merchant_clean)
    )
    SELECT merchant_clean, cadence, cadence_days, charge_count, first_date, last_date,
           CAST(last_date + to_days(CAST(round(cadence_days) AS INTEGER)) AS DATE) AS next_expected,
           round(last_amount, 2) AS last_amount,
           round(prev_amount, 2) AS prev_amount,
           round(first_amount, 2) AS first_amount,
           round(CASE WHEN coalesce(amount_dispersion, 0) <= {STABLE_PRICE} THEN last_amount ELSE med_amt END
                 * 365.25 / cadence_days, 2) AS annualized_cost,
           CASE WHEN prev_amount > 0 THEN round(100.0 * (last_amount - prev_amount) / prev_amount, 1) END AS price_change_pct,
           date_diff('day', last_date, ?::DATE) <= cadence_days * 1.5 + 5 AS is_active,
           category, gap_consistency, amount_dispersion
    FROM scored
    WHERE charge_count >= min_charges
      AND gap_consistency >= {MIN_GAP_CONSISTENCY}
      AND coalesce(amount_dispersion, 0) <= max_dispersion
      AND med_amt > 0
    ORDER BY annualized_cost DESC
    """
    return con.execute(sql, [as_of, as_of, as_of]).df()


def refresh_recurring(con: duckdb.DuckDBPyConnection, as_of: date | None = None) -> int:
    """Rebuild the `recurring` table and transactions.is_recurring flags. Returns active count."""
    df = detect_recurring(con, as_of)
    cols = ["merchant_clean", "cadence", "cadence_days", "charge_count", "first_date", "last_date",
            "next_expected", "last_amount", "prev_amount", "first_amount", "annualized_cost",
            "price_change_pct", "is_active", "category"]
    con.execute("DELETE FROM recurring").fetchall()
    if not df.empty:
        con.register("rec_df", df[cols])
        try:
            con.execute(f"INSERT INTO recurring ({', '.join(cols)}) SELECT {', '.join(cols)} FROM rec_df").fetchall()
        finally:
            con.unregister("rec_df")
    con.execute(
        """
        UPDATE transactions SET is_recurring = (
            kind = 'expense' AND merchant_clean IN (SELECT merchant_clean FROM recurring WHERE is_active)
        )
        """
    ).fetchall()
    return int(df["is_active"].sum()) if not df.empty else 0


def recurring_table(con: duckdb.DuckDBPyConnection, active_only: bool = True) -> pd.DataFrame:
    where = "WHERE is_active" if active_only else ""
    df = con.execute(f"SELECT * FROM recurring {where} ORDER BY annualized_cost DESC").df()
    return _dates(df, "first_date", "last_date", "next_expected")


def price_increases(con: duckdb.DuckDBPyConnection, min_pct: float = 1.0) -> pd.DataFrame:
    return con.execute(
        """
        SELECT merchant_clean, cadence, prev_amount, last_amount, price_change_pct, first_amount,
               round(100.0 * (last_amount - first_amount) / nullif(first_amount, 0), 1) AS change_since_first_pct,
               first_date, last_date, annualized_cost
        FROM recurring
        WHERE is_active
          AND (   (last_amount - prev_amount >= 0.5 AND price_change_pct >= ?)
               OR (last_amount - first_amount >= 0.5 AND 100.0 * (last_amount - first_amount) / first_amount >= ?))
          AND category NOT IN ('Utilities', 'Phone & Internet', 'Housing')   -- usage-based, not price hikes
        ORDER BY greatest(coalesce(price_change_pct, 0), change_since_first_pct) DESC
        """,
        [min_pct, min_pct],
    ).df().pipe(_dates, "first_date", "last_date")


# --------------------------------------------------------------------------- spend summaries

def monthly_burn(con: duckdb.DuckDBPyConnection, days: int = 90, as_of: date | None = None) -> pd.DataFrame:
    as_of = _as_of(as_of)
    return con.execute(
        f"""
        SELECT coalesce(spend_type, 'Unclassified') AS spend_type,
               round(sum(CAST(amount AS DOUBLE)), 2) AS total,
               round(sum(CAST(amount AS DOUBLE)) * {DAYS_PER_MONTH} / ?, 2) AS per_month
        FROM transactions
        WHERE {SPEND} AND posted_date > ?::DATE - to_days(?) AND posted_date <= ?::DATE
        GROUP BY 1
        ORDER BY per_month DESC
        """,
        [days, as_of, days, as_of],
    ).df()


def top_merchants(con: duckdb.DuckDBPyConnection, days: int, limit: int = 15, as_of: date | None = None) -> pd.DataFrame:
    as_of = _as_of(as_of)
    return con.execute(
        f"""
        SELECT merchant_clean AS merchant,
               mode(category) AS category,
               count(*) FILTER (WHERE kind = 'expense') AS charges,
               round(sum(CAST(amount AS DOUBLE)), 2) AS spend
        FROM transactions
        WHERE {SPEND} AND posted_date > ?::DATE - to_days(?) AND posted_date <= ?::DATE
        GROUP BY 1
        HAVING sum(amount) > 0
        ORDER BY spend DESC
        LIMIT ?
        """,
        [as_of, days, as_of, limit],
    ).df()


def monthly_trend(con: duckdb.DuckDBPyConnection, months: int = 12, as_of: date | None = None) -> pd.DataFrame:
    as_of = _as_of(as_of)
    return con.execute(
        f"""
        SELECT CAST(date_trunc('month', posted_date) AS DATE) AS month,
               coalesce(spend_type, 'Unclassified') AS spend_type,
               round(sum(CAST(amount AS DOUBLE)), 2) AS spend
        FROM transactions
        WHERE {SPEND}
          AND posted_date >= CAST(date_trunc('month', ?::DATE) AS DATE) - to_months(?)
          AND posted_date <= ?::DATE
        GROUP BY ALL
        ORDER BY month
        """,
        [as_of, months - 1, as_of],
    ).df()


def category_breakdown(con: duckdb.DuckDBPyConnection, start: date, end: date) -> pd.DataFrame:
    return con.execute(
        f"""
        SELECT coalesce(category, 'Uncategorized') AS category,
               count(*) FILTER (WHERE kind = 'expense') AS charges,
               round(sum(CAST(amount AS DOUBLE)), 2) AS spend
        FROM transactions
        WHERE {SPEND} AND posted_date BETWEEN ? AND ?
        GROUP BY 1
        HAVING sum(amount) <> 0
        ORDER BY spend DESC
        """,
        [start, end],
    ).df()


def convenience_creep(con: duckdb.DuckDBPyConnection, rules: Rules | None = None, days: int = 90,
                      as_of: date | None = None) -> pd.DataFrame:
    """Frequency + spend of convenience buckets, current window vs the window before it."""
    rules = rules or load_rules()
    as_of = _as_of(as_of)
    mapping = pd.DataFrame(
        [{"bucket": b, "category": c} for b, cats in rules.convenience_buckets.items() for c in cats]
    )
    if mapping.empty:
        return pd.DataFrame()
    con.register("bucket_map", mapping)
    try:
        df = con.execute(
            f"""
            WITH t AS (
                SELECT b.bucket, x.posted_date, CAST(x.amount AS DOUBLE) AS amount, x.kind,
                       CASE WHEN x.posted_date > ?::DATE - to_days(?) THEN 'cur' ELSE 'prev' END AS win
                FROM transactions x JOIN bucket_map b ON x.category = b.category
                WHERE x.{SPEND}
                  AND x.posted_date > ?::DATE - to_days(? * 2) AND x.posted_date <= ?::DATE
            )
            SELECT bucket,
                   count(*) FILTER (WHERE win = 'cur' AND kind = 'expense')            AS charges,
                   round(sum(amount) FILTER (WHERE win = 'cur'), 2)                    AS spend,
                   round(avg(amount) FILTER (WHERE win = 'cur' AND kind = 'expense'), 2) AS avg_ticket,
                   round(count(*) FILTER (WHERE win = 'cur' AND kind = 'expense') * 7.0 / ?, 1) AS per_week,
                   round(coalesce(sum(amount) FILTER (WHERE win = 'cur'), 0) * {DAYS_PER_MONTH} / ?, 2) AS per_month,
                   round(sum(amount) FILTER (WHERE win = 'prev'), 2)                   AS prev_spend
            FROM t GROUP BY bucket
            """,
            [as_of, days, as_of, days, as_of, days, days],
        ).df()
    finally:
        con.unregister("bucket_map")
    all_buckets = pd.DataFrame({"bucket": list(rules.convenience_buckets)})
    df = all_buckets.merge(df, on="bucket", how="left")
    df[["charges", "spend", "per_week", "per_month", "prev_spend"]] = df[
        ["charges", "spend", "per_week", "per_month", "prev_spend"]
    ].fillna(0)
    df["change_pct"] = ((df.spend - df.prev_spend) / df.prev_spend.where(df.prev_spend > 0) * 100).round(1)
    df["annualized"] = (df.per_month * 12).round(2)
    return df.sort_values("spend", ascending=False).reset_index(drop=True)


def data_range(con: duckdb.DuckDBPyConnection) -> tuple[date | None, date | None, int]:
    lo, hi, n = con.execute("SELECT min(posted_date), max(posted_date), count(*) FROM transactions").fetchall()[0]
    return lo, hi, n


def window_start(as_of: date, days: int) -> date:
    return as_of - timedelta(days=days)
