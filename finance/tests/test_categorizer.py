import pytest

from categorizer import account_type_for, classify, merchant_key


@pytest.mark.parametrize("raw,expected", [
    ("SQ *BLUE BOTTLE COFFEE 0423 Oakland CA", "BLUE BOTTLE COFFEE OAKLAND"),
    ("TST* JOE'S PIZZA #1234 NEW YORK NY", "JOE'S PIZZA NEW YORK"),
    ("PURCHASE AUTHORIZED ON 03/14 SHELL OIL 57444", "SHELL OIL"),
    ("AMZN Mktp US*2K3LS9QX1", "AMZN MKTP US"),
    ("NETFLIX.COM 866-579-7172 CA", "NETFLIX.COM"),
])
def test_merchant_key(raw, expected):
    assert merchant_key(raw) == expected


def test_rule_match_sets_category_and_spend_type():
    c = classify("NETFLIX.COM 866-579-7172 CA", 15.49, "credit")
    assert (c["merchant_clean"], c["category"], c["spend_type"], c["kind"]) == ("Netflix", "Streaming", "Fixed", "expense")
    assert c["category_source"] == "rule"


def test_unknown_merchant_left_for_llm():
    c = classify("BOB'S HARDWARE EMPORIUM", 42.0, "credit")
    assert c["category"] is None and c["kind"] == "expense"


def test_card_payment_both_sides_excluded():
    card_side = classify("Payment Thank You-Mobile", -1200.0, "credit")
    bank_side = classify("CHASE CREDIT CRD AUTOPAY PPD ID: 4760039224", 1200.0, "depository")
    assert card_side["kind"] == "payment" and bank_side["kind"] == "payment"


def test_inflows():
    assert classify("AMAZON.COM REFUND", -25.0, "credit")["kind"] == "refund"
    assert classify("ACME CORP PAYROLL", -3000.0, "depository")["kind"] == "income"
    assert classify("VENMO CASHOUT", -50.0, "depository")["kind"] == "transfer"


def test_account_type_inference():
    assert account_type_for("Chase Sapphire Preferred") == "credit"
    assert account_type_for("Everyday Checking") == "depository"


def test_generic_bill_pay_from_checking_is_spend():
    # "ONLINE PAYMENT" to a landlord from checking is real spending, not a card payment.
    assert classify("ONLINE PAYMENT RENT PORTAL LLC", 2400.0, "depository")["kind"] == "expense"
    assert classify("ONLINE PAYMENT THANK YOU", -2400.0, "credit")["kind"] == "payment"
