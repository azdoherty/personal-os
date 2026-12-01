import base64
from datetime import date

import pytest

import db
import sync

PAYLOAD = {
    "errors": [],
    "accounts": [
        {
            "id": "ACT-1", "name": "Sapphire Preferred", "currency": "USD", "balance": "-512.33",
            "balance-date": 1764547200, "org": {"name": "Chase", "domain": "chase.com"},
            "transactions": [
                {"id": "T1", "posted": 1764460800, "amount": "-15.49", "description": "NETFLIX.COM"},
                {"id": "T2", "posted": 1764460800, "amount": "800.00", "description": "Payment Thank You-Mobile"},
                {"id": "T3", "posted": 0, "amount": "-9.99", "description": "PENDING THING", "pending": True},
            ],
        }
    ],
}


def test_access_url_parse():
    a = sync.AccessURL.parse("https://user:p%40ss@bridge.simplefin.org/simplefin")
    assert a.base == "https://bridge.simplefin.org/simplefin"
    assert a.username == "user"


def test_claim(monkeypatch):
    calls = {}

    class Resp:
        status_code = 200
        text = "https://u:p@bridge.simplefin.org/simplefin\n"

        def raise_for_status(self):
            pass

    def fake_post(url, **kw):
        calls["url"] = url
        return Resp()

    monkeypatch.setattr(sync.requests, "post", fake_post)
    token = base64.b64encode(b"https://bridge.simplefin.org/simplefin/claim/abc").decode()
    assert sync.claim_access_url(token) == "https://u:p@bridge.simplefin.org/simplefin"
    assert calls["url"].endswith("/claim/abc")


def test_normalize_signs_and_pending():
    accts, txns = sync.normalize(PAYLOAD["accounts"])
    assert accts[0]["account_type"] == "credit"
    by_id = {t["transaction_id"]: t for t in txns}
    assert set(by_id) == {"sf:ACT-1:T1", "sf:ACT-1:T2"}
    assert float(by_id["sf:ACT-1:T1"]["amount"]) == 15.49          # purchase -> positive
    assert by_id["sf:ACT-1:T2"]["kind"] == "payment"                # never counted as spend


def test_upsert_idempotent_and_manual_override_preserved(con):
    accts, txns = sync.normalize(PAYLOAD["accounts"])
    db.upsert_accounts(con, accts)
    assert db.upsert_transactions(con, txns) == 2
    db.set_manual_category(con, "sf:ACT-1:T1", "Entertainment", "Elastic")
    assert db.upsert_transactions(con, txns) == 0
    assert con.execute("SELECT count(*) FROM transactions").fetchone()[0] == 2
    cat, src = con.execute(
        "SELECT category, category_source FROM transactions WHERE transaction_id='sf:ACT-1:T1'").fetchone()
    assert (cat, src) == ("Entertainment", "manual")
