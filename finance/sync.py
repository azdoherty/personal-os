"""Pull accounts + transactions from SimpleFIN Bridge into DuckDB.

Usage:
  python sync.py --claim-token <base64_setup_token>   # one time: saves SIMPLEFIN_ACCESS_URL to .env
  python sync.py                                      # daily: last 90 days, idempotent
  python sync.py --days 30 --no-llm
  python sync.py --start 2026-01-01

Safe to run as often as you like: rows are keyed on SimpleFIN's transaction id, so re-fetching
an overlapping window updates rows in place instead of duplicating them. SimpleFIN Bridge asks
clients to stay under ~24 requests/day; one daily run uses 1-2 requests.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import logging
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit, urlunsplit

import requests

import analytics
import categorizer
import db
from config import ENV_PATH, load_env, load_rules, set_env_value

log = logging.getLogger("sync")

WINDOW_DAYS = 60          # chunk long ranges; Bridge rejects very wide date ranges
HTTP_TIMEOUT = 90


class SimpleFINError(RuntimeError):
    pass


# --------------------------------------------------------------------------- auth

def claim_access_url(setup_token: str) -> str:
    """Exchange a one-time setup token for a permanent access URL (contains credentials)."""
    token = setup_token.strip()
    try:
        claim_url = base64.b64decode(token + "=" * (-len(token) % 4), validate=False).decode().strip()
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise SimpleFINError("Setup token is not valid base64.") from exc
    if not claim_url.startswith("https://"):
        raise SimpleFINError("Decoded setup token is not an https:// claim URL.")
    resp = requests.post(claim_url, headers={"Content-Length": "0"}, timeout=HTTP_TIMEOUT)
    if resp.status_code == 403:
        raise SimpleFINError(
            "Claim refused (403). Setup tokens work once -- if you already claimed it, or it leaked, "
            "disable it in the SimpleFIN Bridge dashboard and create a new one."
        )
    resp.raise_for_status()
    access_url = resp.text.strip()
    if not access_url.startswith("https://") or "@" not in access_url:
        raise SimpleFINError("Unexpected claim response; expected https://user:pass@host/path")
    return access_url


@dataclass(frozen=True)
class AccessURL:
    base: str
    username: str
    password: str

    @classmethod
    def parse(cls, url: str) -> "AccessURL":
        parts = urlsplit(url.strip())
        if parts.scheme != "https" or not parts.username or parts.password is None:
            raise SimpleFINError("SIMPLEFIN_ACCESS_URL must look like https://user:pass@host/simplefin")
        netloc = parts.hostname + (f":{parts.port}" if parts.port else "")
        base = urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))
        return cls(base=base, username=parts.username, password=parts.password)


# --------------------------------------------------------------------------- fetch

def fetch_accounts(access: AccessURL, start: date, end: date) -> tuple[list[dict], list[str]]:
    """GET /accounts for [start, end], chunked. Returns (accounts with merged txns, errors)."""
    merged: dict[str, dict] = {}
    errors: list[str] = []
    window_start = start
    with requests.Session() as http:
        http.auth = (access.username, access.password)
        while window_start <= end:
            window_end = min(window_start + timedelta(days=WINDOW_DAYS), end + timedelta(days=1))
            params = {
                "start-date": int(datetime.combine(window_start, datetime.min.time(), tzinfo=timezone.utc).timestamp()),
                "end-date": int(datetime.combine(window_end, datetime.min.time(), tzinfo=timezone.utc).timestamp()),
            }
            log.debug("GET %s/accounts %s", access.base, params)
            resp = http.get(f"{access.base}/accounts", params=params, timeout=HTTP_TIMEOUT)
            if resp.status_code in (401, 403):
                raise SimpleFINError(
                    f"SimpleFIN returned {resp.status_code}: access revoked or credentials wrong. "
                    "Re-run with --claim-token using a fresh setup token."
                )
            if resp.status_code == 402:
                raise SimpleFINError("SimpleFIN returned 402: your Bridge subscription needs payment.")
            resp.raise_for_status()
            body = resp.json()
            errors.extend(str(e) for e in body.get("errors", []) or [])
            for acct in body.get("accounts", []) or []:
                slot = merged.setdefault(acct["id"], {**acct, "transactions": []})
                slot.update({k: v for k, v in acct.items() if k != "transactions"})
                slot["transactions"].extend(acct.get("transactions", []) or [])
            window_start = window_end
    return list(merged.values()), sorted(set(errors))


# --------------------------------------------------------------------------- normalize

def _decimal(v) -> Decimal | None:
    try:
        return Decimal(str(v)) if v not in (None, "") else None
    except InvalidOperation:
        return None


def normalize(accounts: list[dict], rules=None) -> tuple[list[dict], list[dict]]:
    """SimpleFIN payload -> (account rows, transaction rows) in db conventions."""
    rules = rules or load_rules()
    acct_rows, txn_rows = [], []
    for a in accounts:
        name = a.get("name") or a["id"]
        org = (a.get("org") or {}).get("name") or (a.get("org") or {}).get("domain")
        acct_type = categorizer.account_type_for(name, rules)
        bal_ts = a.get("balance-date")
        acct_rows.append({
            "account_id": a["id"],
            "org_name": org,
            "account_name": name,
            "account_type": acct_type,
            "currency": a.get("currency"),
            "balance": _decimal(a.get("balance")),
            "balance_date": datetime.fromtimestamp(bal_ts, tz=timezone.utc).replace(tzinfo=None) if bal_ts else None,
            "source": "simplefin",
        })
        for t in a.get("transactions", []):
            if t.get("pending") or not t.get("posted"):
                continue  # pending rows get new ids once posted; only store settled ones
            raw_amount = _decimal(t.get("amount"))
            if raw_amount is None:
                log.warning("Skipping txn %s with unparseable amount %r", t.get("id"), t.get("amount"))
                continue
            amount = -raw_amount  # SimpleFIN: negative = money out. DB: positive = money out.
            description = (t.get("description") or t.get("payee") or t.get("memo") or "").strip()
            posted = datetime.fromtimestamp(int(t["posted"]), tz=timezone.utc).date()
            txn_rows.append({
                "transaction_id": f"sf:{a['id']}:{t['id']}",
                "account_id": a["id"],
                "account_name": name,
                "posted_date": posted,
                "amount": amount,
                "description": description,
                "source": "simplefin",
                "is_recurring": False,
                "raw_json": t,
                **categorizer.classify(description, float(amount), acct_type, rules),
            })
    return acct_rows, txn_rows


# --------------------------------------------------------------------------- main

def run_sync(start: date, end: date, use_llm: bool = True) -> dict:
    access_url = os.environ.get("SIMPLEFIN_ACCESS_URL")
    if not access_url:
        raise SimpleFINError(f"SIMPLEFIN_ACCESS_URL is not set. Run: python sync.py --claim-token <token> (writes {ENV_PATH})")
    access = AccessURL.parse(access_url)
    accounts, errors = fetch_accounts(access, start, end)
    for e in errors:
        log.warning("SimpleFIN: %s", e)
    rules = load_rules()
    acct_rows, txn_rows = normalize(accounts, rules)

    with db.session() as con:
        con.execute("BEGIN TRANSACTION").fetchall()
        try:
            db.upsert_accounts(con, acct_rows)
            new = db.upsert_transactions(con, txn_rows)
            replaced_csv = db.reconcile_csv_duplicates(con)
            con.execute("COMMIT").fetchall()
        except Exception:
            con.execute("ROLLBACK").fetchall()
            raise
        cat_stats = categorizer.categorize_pending(con, use_llm=use_llm, rules=rules)
        recurring = analytics.refresh_recurring(con)
        db.log_run(con, "simplefin", f"{start}..{end}", len(txn_rows), new, errors)
    return {
        "accounts": len(acct_rows), "seen": len(txn_rows), "new": new, "csv_replaced": replaced_csv,
        "errors": errors, "recurring": recurring, **cat_stats,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--claim-token", metavar="BASE64", help="exchange a SimpleFIN setup token and save the access URL to .env")
    ap.add_argument("--days", type=int, default=90, help="days of history to fetch (default 90)")
    ap.add_argument("--start", type=date.fromisoformat, help="explicit start date YYYY-MM-DD (overrides --days)")
    ap.add_argument("--end", type=date.fromisoformat, default=None, help="end date YYYY-MM-DD (default today)")
    ap.add_argument("--no-llm", action="store_true", help="skip Claude categorization of unseen merchants")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_env()

    try:
        if args.claim_token:
            access_url = claim_access_url(args.claim_token)
            AccessURL.parse(access_url)
            set_env_value("SIMPLEFIN_ACCESS_URL", access_url)
            db.init_db()
            print(f"Saved SIMPLEFIN_ACCESS_URL to {ENV_PATH} (mode 600). Now run: python sync.py")
            return 0

        end = args.end or date.today()
        start = args.start or (end - timedelta(days=args.days))
        stats = run_sync(start, end, use_llm=not args.no_llm)
    except SimpleFINError as exc:
        log.error("%s", exc)
        return 2
    except requests.RequestException as exc:
        log.error("Network error talking to SimpleFIN: %s", exc)
        return 3

    print(
        f"Synced {stats['accounts']} accounts, {stats['seen']} posted transactions "
        f"({stats['new']} new, {stats['csv_replaced']} CSV duplicates replaced). "
        f"Categorized from cache: {stats['from_cache']}, LLM merchants: {stats['llm_merchants']}, "
        f"uncategorized: {stats['still_pending']}. Recurring merchants: {stats['recurring']}."
    )
    if stats["errors"]:
        print("SimpleFIN reported:", *stats["errors"], sep="\n  - ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
