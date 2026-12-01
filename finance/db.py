"""DuckDB schema, connection handling, and idempotent upserts.

Sign convention for `transactions.amount`:
    positive  = money OUT of the account (purchase, fee, bill payment sent)
    negative  = money IN  (refund, payment received, income)

`kind` decides whether a row counts as spending:
    expense, refund       -> counted (refunds are negative and net against spend)
    payment, transfer,    -> excluded, so paying a card bill from checking never
    income                   double-counts the purchases already on the card
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import date
from difflib import SequenceMatcher
from typing import Iterable, Iterator

import duckdb
import pandas as pd

from config import db_path

SPENDING_KINDS = ("expense", "refund")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    account_id      VARCHAR PRIMARY KEY,
    org_name        VARCHAR,
    account_name    VARCHAR NOT NULL,
    account_type    VARCHAR,            -- credit | depository
    currency        VARCHAR,
    balance         DECIMAL(14, 2),
    balance_date    TIMESTAMP,
    source          VARCHAR NOT NULL,   -- simplefin | csv
    last_synced_at  TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS transactions (
    transaction_id   VARCHAR PRIMARY KEY,
    account_id       VARCHAR NOT NULL,
    account_name     VARCHAR NOT NULL,
    posted_date      DATE NOT NULL,
    amount           DECIMAL(12, 2) NOT NULL,
    description      VARCHAR NOT NULL,
    merchant_key     VARCHAR,
    merchant_clean   VARCHAR,
    category         VARCHAR,
    spend_type       VARCHAR,           -- Fixed | Elastic | One-Off
    kind             VARCHAR NOT NULL,  -- expense | refund | payment | transfer | income
    category_source  VARCHAR,           -- rule | cache | llm | manual | default
    is_recurring     BOOLEAN DEFAULT FALSE,
    source           VARCHAR NOT NULL,  -- simplefin | csv
    raw_json         JSON,
    imported_at      TIMESTAMP DEFAULT current_timestamp,
    updated_at       TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS merchant_cache (
    merchant_key    VARCHAR PRIMARY KEY,
    merchant_name   VARCHAR NOT NULL,
    category        VARCHAR NOT NULL,
    spend_type      VARCHAR NOT NULL,
    source          VARCHAR NOT NULL,   -- llm | manual
    model           VARCHAR,
    created_at      TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS recurring (
    merchant_clean   VARCHAR PRIMARY KEY,
    cadence          VARCHAR NOT NULL,  -- weekly | monthly | quarterly | annual
    cadence_days     DOUBLE NOT NULL,
    charge_count     INTEGER NOT NULL,
    first_date       DATE,
    last_date        DATE,
    next_expected    DATE,
    last_amount      DECIMAL(12, 2),
    prev_amount      DECIMAL(12, 2),
    first_amount     DECIMAL(12, 2),
    annualized_cost  DECIMAL(12, 2),
    price_change_pct DOUBLE,
    is_active        BOOLEAN,
    category         VARCHAR,
    detected_at      TIMESTAMP DEFAULT current_timestamp
);

CREATE TABLE IF NOT EXISTS sync_log (
    run_at        TIMESTAMP DEFAULT current_timestamp,
    source        VARCHAR,
    detail        VARCHAR,
    rows_seen     INTEGER,
    rows_new      INTEGER,
    errors        VARCHAR
);

-- No secondary indexes on purpose: DuckDB's zonemaps make scans of a personal-finance
-- sized table instant, and indexed columns cannot be updated by ON CONFLICT DO UPDATE.
"""

TXN_COLUMNS = (
    "transaction_id", "account_id", "account_name", "posted_date", "amount",
    "description", "merchant_key", "merchant_clean", "category", "spend_type",
    "kind", "category_source", "is_recurring", "source", "raw_json",
)


def connect(read_only: bool = False, path: str | None = None, retries: int = 20) -> duckdb.DuckDBPyConnection:
    """Open the DB, retrying while another process (cron sync / dashboard) holds the lock."""
    target = str(path or db_path())
    delay = 0.25
    for attempt in range(retries):
        try:
            con = duckdb.connect(target, read_only=read_only)
            if not read_only:
                con.execute(SCHEMA).fetchall()
            return con
        except duckdb.IOException as exc:
            if "lock" not in str(exc).lower() or attempt == retries - 1:
                raise
            time.sleep(delay)
            delay = min(delay * 1.5, 3.0)
    raise RuntimeError("unreachable")


@contextmanager
def session(read_only: bool = False, path: str | None = None) -> Iterator[duckdb.DuckDBPyConnection]:
    con = connect(read_only=read_only, path=path)
    try:
        yield con
    finally:
        con.close()


def init_db(path: str | None = None) -> None:
    with session(path=path):
        pass


def upsert_accounts(con: duckdb.DuckDBPyConnection, accounts: Iterable[dict]) -> None:
    for a in accounts:
        con.execute(
            """
            INSERT INTO accounts (account_id, org_name, account_name, account_type, currency,
                                  balance, balance_date, source, last_synced_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, now())
            ON CONFLICT (account_id) DO UPDATE SET
                org_name = excluded.org_name,
                account_name = excluded.account_name,
                account_type = COALESCE(excluded.account_type, accounts.account_type),
                currency = excluded.currency,
                balance = COALESCE(excluded.balance, accounts.balance),
                balance_date = COALESCE(excluded.balance_date, accounts.balance_date),
                last_synced_at = now()
            """,
            [a["account_id"], a.get("org_name"), a["account_name"], a.get("account_type"),
             a.get("currency"), a.get("balance"), a.get("balance_date"), a["source"]],
        ).fetchall()


def upsert_transactions(con: duckdb.DuckDBPyConnection, rows: list[dict]) -> int:
    """Insert new rows; refresh raw fields of existing ones. Returns count of new rows.

    Categorization on existing rows is only replaced when the incoming row carries one
    and the stored row was not manually overridden.
    """
    if not rows:
        return 0
    df = pd.DataFrame([{c: r.get(c) for c in TXN_COLUMNS} for r in rows])
    df["raw_json"] = df["raw_json"].map(lambda v: v if v is None or isinstance(v, str) else json.dumps(v, default=str))
    df["is_recurring"] = df["is_recurring"].fillna(False).astype(bool)
    df = df.drop_duplicates(subset="transaction_id", keep="last")

    con.register("incoming", df)
    try:
        before = con.execute("SELECT count(*) FROM transactions").fetchall()[0][0]
        con.execute(
            f"""
            INSERT INTO transactions ({", ".join(TXN_COLUMNS)})
            SELECT transaction_id, account_id, account_name, CAST(posted_date AS DATE),
                   CAST(amount AS DECIMAL(12,2)), description, merchant_key, merchant_clean,
                   category, spend_type, kind, category_source, is_recurring, source,
                   CAST(raw_json AS JSON)
            FROM incoming
            ON CONFLICT (transaction_id) DO UPDATE SET
                account_name = excluded.account_name,
                posted_date  = excluded.posted_date,
                amount       = excluded.amount,
                description  = excluded.description,
                raw_json     = excluded.raw_json,
                merchant_key = CASE WHEN transactions.category_source = 'manual'
                                    THEN transactions.merchant_key ELSE COALESCE(excluded.merchant_key, transactions.merchant_key) END,
                merchant_clean = CASE WHEN transactions.category_source = 'manual'
                                    THEN transactions.merchant_clean ELSE COALESCE(excluded.merchant_clean, transactions.merchant_clean) END,
                category     = CASE WHEN transactions.category_source = 'manual' OR excluded.category IS NULL
                                    THEN transactions.category ELSE excluded.category END,
                spend_type   = CASE WHEN transactions.category_source = 'manual' OR excluded.spend_type IS NULL
                                    THEN transactions.spend_type ELSE excluded.spend_type END,
                category_source = CASE WHEN transactions.category_source = 'manual' OR excluded.category IS NULL
                                    THEN transactions.category_source ELSE excluded.category_source END,
                kind         = CASE WHEN transactions.category_source = 'manual'
                                    THEN transactions.kind ELSE excluded.kind END,
                updated_at   = now()
            """
        ).fetchall()
        after = con.execute("SELECT count(*) FROM transactions").fetchall()[0][0]
    finally:
        con.unregister("incoming")
    return after - before


def existing_ids(con: duckdb.DuckDBPyConnection, ids: list[str]) -> set[str]:
    if not ids:
        return set()
    df = pd.DataFrame({"transaction_id": ids})
    con.register("probe", df)
    try:
        found = con.execute("SELECT t.transaction_id FROM transactions t JOIN probe USING (transaction_id)").fetchall()
    finally:
        con.unregister("probe")
    return {r[0] for r in found}


# --------------------------------------------------------------------------- dedupe

def _desc_sim(a: str, b: str) -> float:
    return SequenceMatcher(None, (a or "").upper(), (b or "").upper()).ratio()


def fuzzy_match(
    con: duckdb.DuckDBPyConnection,
    candidates: pd.DataFrame,
    against_source: str,
    day_window: int = 2,
) -> dict[str, str]:
    """One-to-one match candidate rows to stored rows of `against_source`.

    `candidates` needs: transaction_id, account_id, posted_date, amount, description.
    A pair matches when it is the same account, amount is equal to the cent, and dates
    are within +/- `day_window` days. Ties are broken by date distance, then description
    similarity. Returns {candidate_id: stored_id}.
    """
    if candidates.empty:
        return {}
    cand = candidates[["transaction_id", "account_id", "posted_date", "amount", "description"]].copy()
    cand["posted_date"] = pd.to_datetime(cand["posted_date"]).dt.date
    cand["amount"] = cand["amount"].astype(float).round(2)
    con.register("cand", cand)
    try:
        pairs = con.execute(
            """
            SELECT c.transaction_id AS cand_id, t.transaction_id AS stored_id,
                   abs(date_diff('day', CAST(c.posted_date AS DATE), t.posted_date)) AS day_gap,
                   c.description AS cand_desc, t.description AS stored_desc
            FROM cand c
            JOIN transactions t
              ON t.account_id = c.account_id
             AND t.source = ?
             AND abs(CAST(t.amount AS DOUBLE) - c.amount) < 0.005
             AND abs(date_diff('day', CAST(c.posted_date AS DATE), t.posted_date)) <= ?
            """,
            [against_source, day_window],
        ).df()
    finally:
        con.unregister("cand")
    if pairs.empty:
        return {}
    pairs["sim"] = [_desc_sim(a, b) for a, b in zip(pairs.cand_desc, pairs.stored_desc)]
    pairs = pairs.sort_values(["day_gap", "sim"], ascending=[True, False])
    used_c, used_s, out = set(), set(), {}
    for row in pairs.itertuples():
        if row.cand_id in used_c or row.stored_id in used_s:
            continue
        used_c.add(row.cand_id)
        used_s.add(row.stored_id)
        out[row.cand_id] = row.stored_id
    return out


def reconcile_csv_duplicates(con: duckdb.DuckDBPyConnection, day_window: int = 2) -> int:
    """Remove CSV rows that duplicate a SimpleFIN row (SimpleFIN is canonical).

    Manual category overrides on the CSV row are carried onto the SimpleFIN row.
    Handles the "imported CSV first, then synced an overlapping window" order.
    """
    csv_rows = con.execute(
        "SELECT transaction_id, account_id, posted_date, amount, description FROM transactions WHERE source = 'csv'"
    ).df()
    matches = fuzzy_match(con, csv_rows, against_source="simplefin", day_window=day_window)
    for csv_id, sf_id in matches.items():
        con.execute(
            """
            UPDATE transactions AS t SET
                category = c.category, spend_type = c.spend_type, kind = c.kind,
                merchant_clean = c.merchant_clean, category_source = 'manual', updated_at = now()
            FROM transactions AS c
            WHERE c.transaction_id = ? AND c.category_source = 'manual' AND t.transaction_id = ?
              AND COALESCE(t.category_source, '') <> 'manual'
            """,
            [csv_id, sf_id],
        ).fetchall()
        con.execute("DELETE FROM transactions WHERE transaction_id = ?", [csv_id]).fetchall()
    return len(matches)


# --------------------------------------------------------------------------- overrides

def set_manual_category(
    con: duckdb.DuckDBPyConnection,
    transaction_id: str,
    category: str,
    spend_type: str,
    kind: str | None = None,
    apply_to_merchant: bool = False,
) -> int:
    """Manually re-categorize a transaction; optionally every txn from that merchant."""
    rows = con.execute(
        "SELECT merchant_key, merchant_clean FROM transactions WHERE transaction_id = ?", [transaction_id]
    ).fetchall()
    if not rows:
        return 0
    merchant_key, merchant_clean = rows[0]
    sets = "category = ?, spend_type = ?, category_source = 'manual', updated_at = now()"
    params: list = [category, spend_type]
    if kind:
        sets += ", kind = ?"
        params.append(kind)
    if apply_to_merchant and merchant_key:
        con.execute(f"UPDATE transactions SET {sets} WHERE merchant_key = ?", params + [merchant_key]).fetchall()
        con.execute(
            """
            INSERT INTO merchant_cache (merchant_key, merchant_name, category, spend_type, source)
            VALUES (?, ?, ?, ?, 'manual')
            ON CONFLICT (merchant_key) DO UPDATE SET
                category = excluded.category, spend_type = excluded.spend_type, source = 'manual'
            """,
            [merchant_key, merchant_clean or merchant_key, category, spend_type],
        ).fetchall()
        return con.execute("SELECT count(*) FROM transactions WHERE merchant_key = ?", [merchant_key]).fetchall()[0][0]
    con.execute(f"UPDATE transactions SET {sets} WHERE transaction_id = ?", params + [transaction_id]).fetchall()
    return 1


def log_run(con: duckdb.DuckDBPyConnection, source: str, detail: str, seen: int, new: int, errors: list[str] | None = None) -> None:
    con.execute(
        "INSERT INTO sync_log (source, detail, rows_seen, rows_new, errors) VALUES (?, ?, ?, ?, ?)",
        [source, detail, seen, new, "; ".join(errors or []) or None],
    ).fetchall()


def to_date(v) -> date:
    if isinstance(v, date):
        return v
    return pd.to_datetime(v).date()
