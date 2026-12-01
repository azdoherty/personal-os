"""Seed a synthetic database to try audit.py / app.py without connecting real accounts.

  FINANCE_DB=demo.duckdb python demo.py
  FINANCE_DB=demo.duckdb python audit.py
  FINANCE_DB=demo.duckdb streamlit run app.py
"""

from __future__ import annotations

import random
import sys
from datetime import date, timedelta

import analytics
import categorizer
import db
from config import db_path, load_rules

TODAY = date.today()


def main() -> int:
    if db_path().name == "finance.duckdb":
        print("Refusing to seed your real finance.duckdb. Run with FINANCE_DB=demo.duckdb.")
        return 1
    rnd = random.Random(42)
    rules = load_rules()
    accounts = [
        {"account_id": "demo-card", "account_name": "Demo Sapphire Card", "account_type": "credit", "source": "csv"},
        {"account_id": "demo-chk", "account_name": "Demo Checking", "account_type": "depository", "source": "csv"},
    ]
    rows: list[dict] = []

    def add(d: date, amt: float, desc: str, acct: dict = accounts[0]) -> None:
        if d > TODAY:
            return
        rows.append({
            "transaction_id": f"demo:{len(rows)}", "account_id": acct["account_id"],
            "account_name": acct["account_name"], "posted_date": d, "amount": round(amt, 2),
            "description": desc, "source": "csv", "raw_json": None,
            **categorizer.classify(desc, amt, acct["account_type"], rules),
        })

    start = TODAY - timedelta(days=400)
    for m in range(14):
        base = date(start.year + (start.month + m - 1) // 12, (start.month + m - 1) % 12 + 1, 1)
        add(base + timedelta(days=2), 2400, "ONLINE PAYMENT RENT PORTAL LLC", accounts[1])
        add(base + timedelta(days=14), 15.49 if m < 10 else 17.99, "NETFLIX.COM 866-579-7172 CA")
        add(base + timedelta(days=8), 11.99, "SPOTIFY USA")
        add(base + timedelta(days=20), 24.99, "PLANET FITNESS #1234")
        add(base + timedelta(days=11), 85 + rnd.uniform(-5, 5), "VERIZON WIRELESS PAYMENTS")
        add(base + timedelta(days=25), rnd.uniform(90, 160), "EVERSOURCE ENERGY", accounts[1])
        add(base + timedelta(days=27), 1800, "CHASE CREDIT CRD AUTOPAY", accounts[1])
        add(base + timedelta(days=27), -1800, "Payment Thank You-Mobile")
        add(base + timedelta(days=1), -4200, "ACME CORP PAYROLL", accounts[1])
        add(base + timedelta(days=15), -4200, "ACME CORP PAYROLL", accounts[1])
    add(TODAY - timedelta(days=200), 139, "AMAZON PRIME MEMBERSHIP")
    add(TODAY - timedelta(days=565), 119, "AMAZON PRIME MEMBERSHIP")
    for d in range(400):
        day = TODAY - timedelta(days=d)
        if rnd.random() < 0.45:
            add(day, rnd.uniform(4.5, 8.5), "STARBUCKS STORE 0" + str(rnd.randint(1000, 9999)))
        if rnd.random() < 0.18 + (0.12 if d < 90 else 0):
            add(day, rnd.uniform(22, 48), "DOORDASH*" + rnd.choice(["CHIPOTLE", "SWEETGREEN", "THAI GARDEN"]))
        if rnd.random() < 0.2:
            add(day, rnd.uniform(12, 140), "AMZN Mktp US*" + "".join(rnd.choices("ABCDEFGH123456789", k=8)))
        if d % 7 == 3:
            add(day, rnd.uniform(70, 190), "TRADER JOE S #552")
        if rnd.random() < 0.08:
            add(day, rnd.uniform(25, 90), "SHELL OIL 57444")
    add(TODAY - timedelta(days=40), 1249, "DELTA AIR LINES")
    add(TODAY - timedelta(days=12), -32.50, "AMAZON.COM REFUND")

    with db.session() as con:
        con.execute("DELETE FROM transactions").fetchall()
        db.upsert_accounts(con, accounts)
        db.upsert_transactions(con, rows)
        # Stand-in for the LLM so the demo needs no API key.
        for key, name, cat, st in [
            ("ONLINE PAYMENT RENT PORTAL LLC", "Rent", "Housing", "Fixed"),
            ("EVERSOURCE ENERGY", "Eversource", "Utilities", "Fixed"),
            ("DELTA AIR LINES", "Delta Air Lines", "Travel", "One-Off"),
        ]:
            con.execute("INSERT OR REPLACE INTO merchant_cache VALUES (?, ?, ?, ?, 'llm', 'demo', now())",
                        [key, name, cat, st]).fetchall()
        categorizer.categorize_pending(con, use_llm=False, rules=rules)
        n = analytics.refresh_recurring(con)
    print(f"Seeded {len(rows)} demo transactions into {db_path()} ({n} active recurring merchants).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
