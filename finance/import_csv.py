"""Historical CSV backfill for Chase, Discover, Amex, Capital One, Fidelity (and generic exports).

Usage:
  python import_csv.py data/chase_2024.csv --account "Chase Sapphire"
  python import_csv.py data/amex.csv --account "Amex Gold" --issuer amex
  python import_csv.py data/bank.csv --account "Checking" --date-col "Txn Date" --desc-col Memo --amount-col Value --outflow positive
  python import_csv.py data/*.csv --account "Discover It" --dry-run

--account is matched against accounts already synced from SimpleFIN (case-insensitive, exact
or unique substring) so CSV history lands on the same account and overlapping rows dedupe:

  * re-importing the same file is a no-op (deterministic sha256 transaction id), and
  * rows that match a SimpleFIN transaction on the same account with the same amount and a
    posted date within +/- 2 days are skipped.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import logging
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import pandas as pd

import analytics
import categorizer
import db
from config import load_env, load_rules

log = logging.getLogger("import_csv")


@dataclass(frozen=True)
class Profile:
    name: str
    required: frozenset[str]          # lowercase headers that identify the issuer
    date: tuple[str, ...]
    desc: tuple[str, ...]
    amount: str | None = None
    debit: str | None = None
    credit: str | None = None
    outflow: str = "negative"          # sign of purchases in the file: negative | positive | auto


# Most specific first. Header names are compared lowercased and stripped.
PROFILES: tuple[Profile, ...] = (
    Profile("fidelity_brokerage", frozenset({"run date", "action", "amount"}),
            date=("run date",), desc=("action", "description"), amount="amount", outflow="negative"),
    Profile("fidelity_card", frozenset({"date", "transaction", "name", "amount"}),
            date=("date",), desc=("name", "memo"), amount="amount", outflow="negative"),
    Profile("capital_one", frozenset({"transaction date", "description", "debit", "credit"}),
            date=("transaction date", "posted date"), desc=("description",), debit="debit", credit="credit"),
    Profile("chase_card", frozenset({"transaction date", "post date", "description", "amount"}),
            date=("transaction date", "post date"), desc=("description",), amount="amount", outflow="negative"),
    Profile("chase_bank", frozenset({"details", "posting date", "description", "amount"}),
            date=("posting date",), desc=("description",), amount="amount", outflow="negative"),
    Profile("discover", frozenset({"trans. date", "description", "amount"}),
            date=("trans. date", "post date"), desc=("description",), amount="amount", outflow="positive"),
    Profile("amex", frozenset({"date", "description", "amount", "card member"}),
            date=("date",), desc=("description",), amount="amount", outflow="positive"),
    Profile("generic", frozenset({"date", "description", "amount"}),
            date=("date", "transaction date", "posted date", "posting date"),
            desc=("description", "payee", "name", "memo"), amount="amount", outflow="auto"),
)
PROFILE_BY_NAME = {p.name: p for p in PROFILES}
ISSUER_ALIASES = {"chase": "chase_card", "amex": "amex", "discover": "discover", "fidelity": "fidelity_card",
                  "capitalone": "capital_one", "capital_one": "capital_one"}

DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y", "%m-%d-%Y", "%d %b %Y", "%b %d, %Y", "%Y/%m/%d")
_DATE_HEADERS = {h for p in PROFILES for h in p.date}


# --------------------------------------------------------------------------- parsing helpers

def parse_date(value: str) -> date | None:
    v = (value or "").strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            continue
    return None


def parse_amount(value: str) -> Decimal | None:
    v = (value or "").strip().replace("$", "").replace(",", "").replace("−", "-")
    if not v:
        return None
    neg = False
    if v.startswith("(") and v.endswith(")"):
        neg, v = True, v[1:-1]
    if v.upper().endswith("CR"):
        neg, v = True, v[:-2].strip()
    try:
        d = Decimal(v)
    except InvalidOperation:
        return None
    return -d if neg else d


def norm_header(h: str | None) -> str:
    """'Amount ($)' -> 'amount'; case/whitespace-insensitive."""
    return re.sub(r"\s*\(\$\)\s*$", "", (h or "").strip()).lower()


def read_rows(path: Path) -> tuple[list[str], list[dict]]:
    """Read a CSV, skipping any preamble (Fidelity) until a header with a date column."""
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    lines = text.splitlines()
    for i, line in enumerate(lines):
        cells = [norm_header(c) for c in next(csv.reader([line]), [])]
        if any(c in _DATE_HEADERS for c in cells) and len(cells) >= 3:
            reader = csv.DictReader(io.StringIO("\n".join(lines[i:])))
            headers = [norm_header(h) for h in (reader.fieldnames or [])]
            rows = [{norm_header(k): (v or "").strip() for k, v in r.items() if k is not None} for r in reader]
            return headers, rows
    raise ValueError(f"{path}: could not find a header row with a date column")


def detect_profile(headers: list[str]) -> Profile:
    hs = {norm_header(h) for h in headers}
    for p in PROFILES:
        if p.required <= hs:
            return p
    raise ValueError(
        f"Unrecognized columns {sorted(hs)}. Pass --date-col/--desc-col/--amount-col (and --outflow)."
    )


def _first(row: dict, cols: tuple[str, ...]) -> str:
    for c in cols:
        if row.get(c):
            return row[c]
    return ""


def infer_outflow_sign(raw: list[tuple[str, Decimal]], rules) -> str:
    """For files with no documented convention: card payments are inflows; else majority = purchases."""
    pay = [amt for desc, amt in raw
           if categorizer._any(rules.payment_patterns + rules.card_payment_patterns, desc)]
    if pay:
        return "positive" if sum(1 for a in pay if a < 0) >= len(pay) / 2 else "negative"
    neg = sum(1 for _, a in raw if a < 0)
    return "negative" if neg >= len(raw) / 2 else "positive"


def txn_hash(account_name: str, posted: date, amount: Decimal, description: str) -> str:
    key = f"{account_name}|{posted.isoformat()}|{amount:.2f}|{description}"
    return hashlib.sha256(key.encode()).hexdigest()


def parse_file(path: Path, profile: Profile, rules) -> tuple[list[dict], int]:
    """Return ([{posted_date, amount(+ = outflow), description, raw}], skipped_count)."""
    _, rows = read_rows(path)
    parsed: list[tuple[date, Decimal, str, dict]] = []
    skipped = 0
    for r in rows:
        d = parse_date(_first(r, profile.date))
        desc = _first(r, profile.desc)
        if profile.name == "fidelity_brokerage" and r.get("description"):
            desc = f"{r.get('action', '')} {r['description']}".strip()
        if profile.debit:
            debit, credit = parse_amount(r.get(profile.debit, "")), parse_amount(r.get(profile.credit, ""))
            amt = (debit or Decimal(0)) - (credit or Decimal(0)) if (debit or credit) else None
            sign_ready = True
        else:
            amt = parse_amount(r.get(profile.amount or "", ""))
            sign_ready = False
        if d is None or amt is None or not desc:
            skipped += 1
            continue
        parsed.append((d, amt, desc, {**r, "_sign_ready": sign_ready}))

    outflow = profile.outflow
    if outflow == "auto" and parsed:
        outflow = infer_outflow_sign([(p[2], p[1]) for p in parsed], rules)
        log.info("%s: inferred purchases are %s amounts", path.name, outflow)

    out = []
    for d, amt, desc, raw in parsed:
        if not raw.pop("_sign_ready"):
            amt = -amt if outflow == "negative" else amt
        out.append({"posted_date": d, "amount": amt.quantize(Decimal("0.01")), "description": desc, "raw": raw})
    return out, skipped


# --------------------------------------------------------------------------- accounts

def resolve_account(con, name: str, account_type: str | None, rules) -> dict:
    accts = con.execute("SELECT account_id, account_name, account_type FROM accounts").df()
    if not accts.empty:
        lname = name.lower()
        exact = accts[accts.account_name.str.lower() == lname]
        hit = exact if len(exact) == 1 else accts[accts.account_name.str.lower().str.contains(re.escape(lname))]
        if len(hit) == 1:
            r = hit.iloc[0]
            return {"account_id": r.account_id, "account_name": r.account_name,
                    "account_type": account_type or r.account_type or categorizer.account_type_for(r.account_name, rules)}
        if len(hit) > 1:
            raise ValueError(f"--account {name!r} is ambiguous: {', '.join(hit.account_name)}")
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    log.warning("No synced account matches %r; creating CSV-only account. Fuzzy dedupe against SimpleFIN "
                "needs the same account -- use the synced account's name if one exists.", name)
    acct = {"account_id": f"csv:{slug}", "account_name": name,
            "account_type": account_type or categorizer.account_type_for(name, rules)}
    db.upsert_accounts(con, [{**acct, "source": "csv"}])
    return acct


# --------------------------------------------------------------------------- main

def import_file(con, path: Path, account: dict, profile: Profile, rules, day_window: int, dry_run: bool) -> dict:
    parsed, bad = parse_file(path, profile, rules)
    rows, seen_keys = [], {}
    for p in parsed:
        base = txn_hash(account["account_name"], p["posted_date"], p["amount"], p["description"])
        n = seen_keys.get(base, 0) + 1   # identical same-day charges (two $5 coffees) stay distinct
        seen_keys[base] = n
        tid = "csv:" + (base if n == 1 else hashlib.sha256(f"{base}#{n}".encode()).hexdigest())
        rows.append({
            "transaction_id": tid,
            "account_id": account["account_id"],
            "account_name": account["account_name"],
            "posted_date": p["posted_date"],
            "amount": p["amount"],
            "description": p["description"],
            "source": "csv",
            "is_recurring": False,
            "raw_json": {"file": path.name, "profile": profile.name, **p["raw"]},
            **categorizer.classify(p["description"], float(p["amount"]), account["account_type"], rules),
        })

    already = db.existing_ids(con, [r["transaction_id"] for r in rows])
    fresh = [r for r in rows if r["transaction_id"] not in already]
    matches = db.fuzzy_match(con, pd.DataFrame(fresh), against_source="simplefin", day_window=day_window) if fresh else {}
    to_insert = [r for r in fresh if r["transaction_id"] not in matches]
    new = 0 if dry_run else db.upsert_transactions(con, to_insert)
    return {"file": path.name, "profile": profile.name, "parsed": len(rows), "unparseable": bad,
            "already_imported": len(already), "simplefin_dupes": len(matches),
            "inserted": new if not dry_run else len(to_insert)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--account", required=True, help="account name (matched against synced SimpleFIN accounts)")
    ap.add_argument("--account-type", choices=["credit", "depository"], help="override credit/bank inference")
    ap.add_argument("--issuer", choices=sorted(set(ISSUER_ALIASES) | {p.name for p in PROFILES}),
                    help="force a column profile instead of auto-detecting")
    ap.add_argument("--date-col")
    ap.add_argument("--desc-col")
    ap.add_argument("--amount-col")
    ap.add_argument("--outflow", choices=["negative", "positive", "auto"],
                    help="sign of purchases in the file (custom mapping / override)")
    ap.add_argument("--day-window", type=int, default=2, help="fuzzy-match date tolerance (default 2)")
    ap.add_argument("--dry-run", action="store_true", help="parse and dedupe, but write nothing")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(message)s")
    load_env()
    rules = load_rules()

    custom = args.date_col or args.desc_col or args.amount_col
    if custom and not (args.date_col and args.desc_col and args.amount_col):
        ap.error("custom mapping needs all of --date-col, --desc-col, --amount-col")

    with db.session() as con:
        account = resolve_account(con, args.account, args.account_type, rules)
        results = []
        for path in args.files:
            if custom:
                profile = Profile("custom", frozenset(), date=(args.date_col.lower(),), desc=(args.desc_col.lower(),),
                                  amount=args.amount_col.lower(), outflow=args.outflow or "auto")
            else:
                if args.issuer:
                    profile = PROFILE_BY_NAME[ISSUER_ALIASES.get(args.issuer, args.issuer)]
                else:
                    profile = detect_profile(read_rows(path)[0])
                if args.outflow:
                    profile = Profile(**{**profile.__dict__, "outflow": args.outflow})
            results.append(import_file(con, path, account, profile, rules, args.day_window, args.dry_run))

        if not args.dry_run:
            stats = categorizer.categorize_pending(con, use_llm=not args.no_llm, rules=rules)
            analytics.refresh_recurring(con)
            for r in results:
                db.log_run(con, "csv", r["file"], r["parsed"], r["inserted"])

    print(f"Account: {account['account_name']} ({account['account_id']}, {account['account_type']})")
    for r in results:
        print(f"  {r['file']} [{r['profile']}]: {r['parsed']} rows, {r['inserted']} "
              f"{'would be ' if args.dry_run else ''}inserted, {r['already_imported']} already imported, "
              f"{r['simplefin_dupes']} matched SimpleFIN (+/-{args.day_window}d), {r['unparseable']} unparseable")
    if not args.dry_run:
        print(f"Categorized from cache: {stats['from_cache']}, LLM merchants: {stats['llm_merchants']}, "
              f"uncategorized: {stats['still_pending']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
