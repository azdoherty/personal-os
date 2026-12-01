"""Merchant cleaning, transaction-kind detection, rule tagging, and LLM fallback.

Pipeline for every transaction:
  1. clean description -> `merchant_key` (stable cache key)
  2. classify kind (expense / refund / payment / transfer / income)
  3. first matching rule in rules.yaml -> merchant name, category, spend_type
  4. otherwise: merchant_cache lookup (LLM results + manual "apply to merchant" overrides)
  5. otherwise: batch the still-unknown merchant keys to Claude once, cache the answers

Only merchant strings and amount summaries from *spending* rows are sent to the LLM --
never account names/numbers, balances, or transfer/P2P descriptions.

CLI:
  python categorizer.py               # categorize anything still pending
  python categorizer.py --reapply     # re-run rules.yaml over all non-manual rows
  python categorizer.py --no-llm      # rules + cache only
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from typing import Literal

import duckdb
import pandas as pd
from pydantic import BaseModel, create_model

import db
from config import Rules, llm_model, load_env, load_rules

log = logging.getLogger("categorizer")

SPEND_TYPES = ("Fixed", "Elastic", "One-Off")
NON_SPEND_CATEGORY = {"payment": "Credit Card Payment", "transfer": "Transfer", "income": "Income"}
LLM_BATCH_SIZE = 40

_US_STATES = (
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ "
    "NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC"
).split()
_NOISE = [
    re.compile(r"\b(?:X{2,}|\*{2,})\d{2,}\b"),                 # masked card numbers
    re.compile(r"#\s*\d+"),                                    # store numbers
    re.compile(r"\b\d{3}[-.\s]?\d{3}[-.\s]?\d{4}\b"),          # phone numbers
    re.compile(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b"),           # dates
    re.compile(r"\b[A-Z]*\d[A-Z0-9]*\b"),                      # tokens containing digits (refs, store ids)
    re.compile(r"[*_]+"),
]
_TRAILING_STATE = re.compile(r"\s+(?:" + "|".join(_US_STATES) + r")$")
_WS = re.compile(r"\s+")


# --------------------------------------------------------------------------- cleaning

def merchant_key(description: str, rules: Rules | None = None) -> str:
    """Normalize a raw bank description into a stable merchant key."""
    rules = rules or load_rules()
    s = (description or "").upper().strip()
    for _ in range(3):  # prefixes can stack ("POS DEBIT SQ *FOO")
        before = s
        for rx in rules.strip_prefixes:
            s = rx.sub("", s).strip()
        if s == before:
            break
    for rx in _NOISE:
        s = rx.sub(" ", s)
    s = _WS.sub(" ", s).strip(" -.,/")
    s = _TRAILING_STATE.sub("", s).strip(" -.,/")
    return s or (description or "").upper().strip() or "UNKNOWN"


_KEEP_UPPER = {"USA", "US", "CVS", "BP", "LLC", "ATM", "TJ", "IKEA", "AT&T", "UPS", "USPS", "DMV", "HBO"}


def display_name(key: str) -> str:
    """Readable fallback name until a rule or the LLM provides a canonical one."""
    return " ".join(w if w in _KEEP_UPPER else w.title() for w in key.split())


def account_type_for(account_name: str, rules: Rules | None = None) -> str:
    rules = rules or load_rules()
    override = rules.account_types.get((account_name or "").lower())
    if override:
        return override
    if any(rx.search(account_name or "") for rx in rules.credit_account_patterns):
        return "credit"
    return "depository"


def _any(patterns, text: str) -> bool:
    return any(rx.search(text) for rx in patterns)


def classify(description: str, amount: float, account_type: str, rules: Rules | None = None) -> dict:
    """Deterministic classification. `amount` uses the db sign convention (+ = outflow).

    Returns merchant_key, merchant_clean, kind, and -- if a rule matched -- category,
    spend_type, category_source='rule'. Unmatched spending rows have category=None.
    """
    rules = rules or load_rules()
    desc = description or ""
    key = merchant_key(desc, rules)
    rule = next((r for r in rules.merchant_rules if r.pattern.search(desc)), None)

    if rule and rule.kind:
        kind = rule.kind
        if kind == "expense" and amount < 0:
            kind = "refund"
    elif _any(rules.card_payment_patterns, desc) or (
        account_type == "credit" and amount < 0 and _any(rules.payment_patterns, desc)
    ):
        kind = "payment"
    elif _any(rules.transfer_patterns, desc):
        kind = "transfer"
    elif amount >= 0:
        kind = "expense"
    elif account_type == "credit" or (rule and rule.category):
        kind = "refund"
    else:
        kind = "income"

    out = {
        "merchant_key": key,
        "merchant_clean": rule.merchant if rule else display_name(key),
        "kind": kind,
        "category": None,
        "spend_type": None,
        "category_source": None,
    }
    if kind in NON_SPEND_CATEGORY:
        out.update(category=NON_SPEND_CATEGORY[kind], spend_type=None, category_source="rule")
    elif rule and rule.category:
        out.update(
            category=rule.category,
            spend_type=rule.spend_type or rules.category_spend_type.get(rule.category, "Elastic"),
            category_source="rule",
        )
    return out


# --------------------------------------------------------------------------- cache

def apply_cache(con: duckdb.DuckDBPyConnection) -> int:
    """Fill uncategorized spending rows from merchant_cache."""
    before = _pending_count(con)
    con.execute(
        """
        UPDATE transactions AS t SET
            merchant_clean  = m.merchant_name,
            category        = m.category,
            spend_type      = m.spend_type,
            category_source = CASE WHEN m.source = 'manual' THEN 'manual' ELSE 'cache' END,
            updated_at      = now()
        FROM merchant_cache AS m
        WHERE t.merchant_key = m.merchant_key
          AND t.category IS NULL
          AND t.kind IN ('expense', 'refund')
        """
    ).fetchall()
    return before - _pending_count(con)


def _pending_count(con: duckdb.DuckDBPyConnection) -> int:
    return con.execute(
        "SELECT count(*) FROM transactions WHERE category IS NULL AND kind IN ('expense', 'refund')"
    ).fetchall()[0][0]


# --------------------------------------------------------------------------- LLM fallback

SYSTEM_PROMPT = """You categorize merchants from personal credit card and bank statements.

For each merchant you receive a cleaned merchant_key, up to three raw statement descriptions,
how many charges were seen, and the median charge amount in USD. Return exactly one label per
merchant_key, copying merchant_key verbatim.

- merchant_name: the human-readable brand or business name (e.g. "Chipotle", "Planet Fitness",
  "City of Portsmouth Water"). Drop store numbers, cities and payment-processor prefixes.
- category: the single best category from the allowed list. Use "Other" only when the
  description gives no usable signal.
- spend_type:
  * Fixed    -- contractual or recurring obligations that are hard to change month to month
                (rent, insurance, utilities, phone, subscriptions, memberships, loan payments).
  * Elastic  -- discretionary or variable spend you could dial up or down (groceries, dining,
                takeout, delivery, shopping, rideshare, gas, entertainment).
  * One-Off  -- irregular, lumpy purchases unlikely to repeat soon (travel bookings, furniture,
                electronics, medical procedures, annual taxes, repairs).
Use the charge count and amount as evidence: many small charges suggest Elastic; a single large
charge suggests One-Off; a steady identical amount suggests Fixed."""


def _label_models(categories: tuple[str, ...]):
    CategoryT = Literal[categories]  # type: ignore[valid-type]
    SpendT = Literal[SPEND_TYPES]  # type: ignore[valid-type]
    Label = create_model("MerchantLabel", merchant_key=(str, ...), merchant_name=(str, ...),
                         category=(CategoryT, ...), spend_type=(SpendT, ...))
    Batch = create_model("MerchantLabelBatch", labels=(list[Label], ...))
    return Label, Batch


class LLMCategorizer:
    def __init__(self, rules: Rules, model: str | None = None):
        import anthropic  # imported lazily so --no-llm runs never need the SDK configured

        self._anthropic = anthropic
        self.client = anthropic.Anthropic(max_retries=4)
        self.model = model or llm_model()
        self.rules = rules
        self.categories = tuple(c for c in rules.categories)
        _, self.Batch = _label_models(self.categories)

    def label(self, merchants: list[dict]) -> list[BaseModel]:
        payload = json.dumps(merchants, indent=1)
        try:
            response = self.client.messages.parse(
                model=self.model,
                max_tokens=8000,
                system=SYSTEM_PROMPT + "\n\nAllowed categories:\n" + "\n".join(f"- {c}" for c in self.categories),
                messages=[{"role": "user", "content": f"Label these merchants:\n{payload}"}],
                output_format=self.Batch,
            )
        except self._anthropic.RateLimitError as exc:
            log.warning("LLM rate limited; leaving %d merchants pending (%s)", len(merchants), exc)
            return []
        except self._anthropic.APIStatusError as exc:
            log.error("LLM request failed with HTTP %s: %s", exc.status_code, exc.message)
            return []
        except self._anthropic.APIConnectionError as exc:
            log.error("Could not reach the Anthropic API: %s", exc)
            return []
        if response.stop_reason not in ("end_turn", "stop_sequence") or response.parsed_output is None:
            log.warning("LLM returned no usable labels (stop_reason=%s)", response.stop_reason)
            return []
        wanted = {m["merchant_key"] for m in merchants}
        return [lbl for lbl in response.parsed_output.labels if lbl.merchant_key in wanted]


def _pending_merchants(con: duckdb.DuckDBPyConnection) -> list[dict]:
    df = con.execute(
        """
        SELECT merchant_key,
               list(DISTINCT description)[1:3]          AS examples,
               count(*)                                  AS n_charges,
               round(median(abs(CAST(amount AS DOUBLE))), 2) AS median_amount
        FROM transactions
        WHERE category IS NULL AND kind IN ('expense', 'refund') AND merchant_key IS NOT NULL
        GROUP BY merchant_key
        ORDER BY n_charges DESC
        """
    ).df()
    return [
        {"merchant_key": r.merchant_key, "examples": list(r.examples), "n_charges": int(r.n_charges),
         "median_amount": float(r.median_amount)}
        for r in df.itertuples()
    ]


def run_llm(con: duckdb.DuckDBPyConnection, rules: Rules, model: str | None = None) -> int:
    """Label every pending merchant via Claude, caching results. Returns merchants labeled."""
    pending = _pending_merchants(con)
    if not pending:
        return 0
    if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        log.info("%d merchants need categorizing but no ANTHROPIC_API_KEY is set; skipping LLM.", len(pending))
        return 0
    llm = LLMCategorizer(rules, model)
    labeled = 0
    for i in range(0, len(pending), LLM_BATCH_SIZE):
        batch = pending[i : i + LLM_BATCH_SIZE]
        labels = llm.label(batch)
        for lbl in labels:
            con.execute(
                """
                INSERT INTO merchant_cache (merchant_key, merchant_name, category, spend_type, source, model)
                VALUES (?, ?, ?, ?, 'llm', ?)
                ON CONFLICT (merchant_key) DO NOTHING
                """,
                [lbl.merchant_key, lbl.merchant_name, lbl.category, lbl.spend_type, llm.model],
            ).fetchall()
        labeled += len(labels)
        log.info("LLM labeled %d/%d merchants in batch %d", len(labels), len(batch), i // LLM_BATCH_SIZE + 1)
    apply_cache(con)
    return labeled


# --------------------------------------------------------------------------- orchestration

def categorize_pending(con: duckdb.DuckDBPyConnection, use_llm: bool = True, rules: Rules | None = None) -> dict:
    rules = rules or load_rules()
    from_cache = apply_cache(con)
    from_llm = run_llm(con, rules) if use_llm else 0
    remaining = _pending_count(con)
    return {"from_cache": from_cache, "llm_merchants": from_llm, "still_pending": remaining}


def reapply_rules(con: duckdb.DuckDBPyConnection, rules: Rules | None = None) -> int:
    """Re-run classify() over every non-manual row (after editing rules.yaml)."""
    rules = rules or load_rules()
    df = con.execute(
        """
        SELECT t.transaction_id, t.description, CAST(t.amount AS DOUBLE) AS amount, t.account_name,
               a.account_type
        FROM transactions t LEFT JOIN accounts a USING (account_id)
        WHERE COALESCE(t.category_source, '') <> 'manual'
        """
    ).df()
    if df.empty:
        return 0
    updates = []
    for r in df.itertuples():
        acct_type = r.account_type if isinstance(r.account_type, str) else account_type_for(r.account_name, rules)
        c = classify(r.description, r.amount, acct_type, rules)
        updates.append({"transaction_id": r.transaction_id, **c})
    up = pd.DataFrame(updates)
    con.register("reclass", up)
    try:
        con.execute(
            """
            UPDATE transactions AS t SET
                merchant_key = u.merchant_key, merchant_clean = u.merchant_clean, kind = u.kind,
                category = u.category, spend_type = u.spend_type, category_source = u.category_source,
                updated_at = now()
            FROM reclass AS u
            WHERE t.transaction_id = u.transaction_id
            """
        ).fetchall()
    finally:
        con.unregister("reclass")
    return len(up)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reapply", action="store_true", help="re-run rules.yaml over all non-manual rows first")
    ap.add_argument("--no-llm", action="store_true", help="skip the Claude fallback")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
    load_env()
    with db.session() as con:
        if args.reapply:
            print(f"Re-applied rules to {reapply_rules(con)} transactions.")
        stats = categorize_pending(con, use_llm=not args.no_llm)
    print(f"From cache: {stats['from_cache']} rows | LLM-labeled merchants: {stats['llm_merchants']} | "
          f"still uncategorized: {stats['still_pending']} rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
