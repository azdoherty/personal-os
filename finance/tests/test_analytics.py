import random
from datetime import date, timedelta

import analytics
import categorizer
import db

AS_OF = date(2026, 11, 30)


def _row(i, d, amt, desc, kind_hint_account="credit"):
    c = categorizer.classify(desc, amt, kind_hint_account)
    return {"transaction_id": f"t{i}", "account_id": "A", "account_name": "Card", "posted_date": d,
            "amount": amt, "description": desc, "source": "simplefin", "raw_json": None, **c}


def _seed(con):
    rows, i = [], 0
    # Monthly Netflix with a price increase on the last charge
    for m in range(12):
        d = date(2025, 12, 15) + timedelta(days=round(30.44 * m))
        rows.append(_row(i, d, 17.99 if m == 11 else 15.49, "NETFLIX.COM")); i += 1
    # Weekly meal kit
    for w in range(20):
        rows.append(_row(i, AS_OF - timedelta(days=7 * w + 1), 59.99, "HELLOFRESH WEEKLY BOX")); i += 1
    # Annual domain renewal
    for y in (date(2024, 11, 20), date(2025, 11, 20), date(2026, 11, 20)):
        rows.append(_row(i, y, 120.00, "AMAZON PRIME MEMBERSHIP")); i += 1
    # Lapsed monthly gym (last charge 5 months ago)
    for m in range(5):
        rows.append(_row(i, date(2026, 1, 3) + timedelta(days=round(30.44 * m)), 24.99, "PLANET FITNESS")); i += 1
    # Random groceries -- variable amounts, must not be flagged
    rnd = random.Random(7)
    for k in range(40):
        rows.append(_row(i, AS_OF - timedelta(days=rnd.randint(0, 180)), round(rnd.uniform(20, 180), 2), "TRADER JOE S")); i += 1
    # Lots of DoorDash
    for k in range(30):
        rows.append(_row(i, AS_OF - timedelta(days=k * 3), 28.50, "DOORDASH*CHIPOTLE")); i += 1
    # Card payment that must not count
    rows.append(_row(i, AS_OF - timedelta(days=5), -2500.0, "Payment Thank You-Mobile")); i += 1
    db.upsert_transactions(con, rows)


def test_recurring_detection(con):
    _seed(con)
    active = analytics.refresh_recurring(con, AS_OF)
    rec = analytics.recurring_table(con, active_only=False).set_index("merchant_clean")
    assert rec.loc["Netflix", "cadence"] == "monthly"
    assert rec.loc["Netflix", "price_change_pct"] > 15
    assert rec.loc["Amazon Prime", "cadence"] == "annual"
    assert rec.loc["Hellofresh Weekly Box", "cadence"] == "weekly"
    assert not rec.loc["Planet Fitness", "is_active"]
    assert "Trader Joe's" not in rec.index
    assert active == 3 + ("DoorDash" in rec.index)  # DoorDash every 3 days isn't a cadence
    hikes = analytics.price_increases(con)
    assert list(hikes.merchant_clean) == ["Netflix"]
    flagged = con.execute("SELECT count(*) FROM transactions WHERE is_recurring").fetchone()[0]
    assert flagged == 12 + 20 + 3


def test_burn_and_creep_exclude_payments(con):
    _seed(con)
    burn = analytics.monthly_burn(con, 90, AS_OF)
    assert burn.total.sum() > 0
    top = analytics.top_merchants(con, 90, 15, AS_OF)
    assert "Payment Thank You-Mobile" not in set(top.merchant)
    creep = analytics.convenience_creep(con, None, 90, AS_OF).set_index("bucket")
    assert creep.loc["Food Delivery", "charges"] == 30
    assert creep.loc["Food Delivery", "per_week"] == round(30 * 7 / 90, 1)
