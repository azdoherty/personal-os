from datetime import date, datetime, timezone
from decimal import Decimal

import db
import import_csv
import sync
from config import load_rules

NETFLIX_SF_TS = int(datetime(2026, 11, 30, 12, tzinfo=timezone.utc).timestamp())  # CSV says 11/28

CHASE = """Transaction Date,Post Date,Description,Category,Type,Amount,Memo
11/28/2026,11/29/2026,NETFLIX.COM,Entertainment,Sale,-15.49,
11/20/2026,11/21/2026,STARBUCKS STORE 123,Food & Drink,Sale,-6.25,
11/20/2026,11/21/2026,STARBUCKS STORE 123,Food & Drink,Sale,-6.25,
11/15/2026,11/15/2026,Payment Thank You-Mobile,,Payment,500.00,
"""
DISCOVER = """Trans. Date,Post Date,Description,Amount,Category
11/02/2026,11/02/2026,TRADER JOE S #123,54.10,Supermarkets
11/05/2026,11/05/2026,INTERNET PAYMENT - THANK YOU,-200.00,Payments and Credits
"""
FIDELITY = """Brokerage

Run Date,Action,Symbol,Description,Type,Quantity,Price ($),Commission ($),Fees ($),Accrued Interest ($),Amount ($),Settlement Date
11/03/2026,DEBIT CARD PURCHASE WHOLEFDS,,No Description,Cash,,,,,,-88.12,
11/04/2026,DIRECT DEPOSIT ACME PAYROLL,,No Description,Cash,,,,,,2500.00,

"The data and information in this spreadsheet is provided to you solely for your use..."
"""


def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return p


def test_profiles_and_signs(tmp_path):
    rules = load_rules()
    for name, text, profile, expect in [
        ("chase.csv", CHASE, "chase_card", Decimal("15.49")),
        ("discover.csv", DISCOVER, "discover", Decimal("54.10")),
    ]:
        p = _write(tmp_path, name, text)
        prof = import_csv.detect_profile(import_csv.read_rows(p)[0])
        assert prof.name == profile
        rows, bad = import_csv.parse_file(p, prof, rules)
        assert rows[0]["amount"] == expect and bad == 0


def test_fidelity_preamble(tmp_path):
    p = _write(tmp_path, "fid.csv", FIDELITY)
    prof = import_csv.detect_profile(import_csv.read_rows(p)[0])
    assert prof.name == "fidelity_brokerage"
    rows, bad = import_csv.parse_file(p, prof, load_rules())
    assert [r["amount"] for r in rows] == [Decimal("88.12"), Decimal("-2500.00")]


def test_amex_generic_auto_sign(tmp_path):
    p = _write(tmp_path, "amex.csv", "Date,Description,Amount\n11/01/2026,UBER EATS,32.10\n"
               "11/03/2026,AMEX EPAYMENT ACH PMT,-400.00\n11/04/2026,HULU,18.99\n")
    prof = import_csv.detect_profile(import_csv.read_rows(p)[0])
    rows, _ = import_csv.parse_file(p, prof, load_rules())
    assert rows[0]["amount"] == Decimal("32.10") and rows[1]["amount"] == Decimal("-400.00")


def test_import_dedupes(con, tmp_path):
    rules = load_rules()
    # A SimpleFIN copy of the Netflix charge posted one day later.
    accts, txns = sync.normalize([{
        "id": "ACT-1", "name": "Sapphire Preferred", "currency": "USD", "balance": "0",
        "transactions": [{"id": "N1", "posted": NETFLIX_SF_TS, "amount": "-15.49", "description": "NETFLIX.COM"}],
    }])
    db.upsert_accounts(con, accts)
    db.upsert_transactions(con, txns)

    p = _write(tmp_path, "chase.csv", CHASE)
    acct = import_csv.resolve_account(con, "sapphire", None, rules)
    assert acct["account_id"] == "ACT-1"
    prof = import_csv.detect_profile(import_csv.read_rows(p)[0])
    r1 = import_csv.import_file(con, p, acct, prof, rules, 2, dry_run=False)
    assert r1["simplefin_dupes"] == 1 and r1["inserted"] == 3      # both identical Starbucks rows kept
    r2 = import_csv.import_file(con, p, acct, prof, rules, 2, dry_run=False)
    assert r2["inserted"] == 0 and r2["already_imported"] == 3
    assert con.execute("SELECT count(*) FROM transactions").fetchone()[0] == 4


def test_reconcile_when_csv_imported_first(con, tmp_path):
    rules = load_rules()
    db.upsert_accounts(con, [{"account_id": "ACT-1", "account_name": "Sapphire Preferred", "source": "simplefin"}])
    p = _write(tmp_path, "chase.csv", CHASE)
    acct = import_csv.resolve_account(con, "Sapphire Preferred", None, rules)
    prof = import_csv.detect_profile(import_csv.read_rows(p)[0])
    import_csv.import_file(con, p, acct, prof, rules, 2, dry_run=False)
    csv_netflix = con.execute("SELECT transaction_id FROM transactions WHERE description='NETFLIX.COM'").fetchone()[0]
    db.set_manual_category(con, csv_netflix, "Entertainment", "Elastic")

    _, txns = sync.normalize([{
        "id": "ACT-1", "name": "Sapphire Preferred",
        "transactions": [{"id": "N1", "posted": NETFLIX_SF_TS, "amount": "-15.49", "description": "NETFLIX.COM"}],
    }])
    db.upsert_transactions(con, txns)
    assert db.reconcile_csv_duplicates(con) == 1
    rows = con.execute("SELECT transaction_id, category, category_source FROM transactions WHERE description='NETFLIX.COM'").fetchall()
    assert rows == [("sf:ACT-1:N1", "Entertainment", "manual")]
