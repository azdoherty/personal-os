"""LLM fallback flow with a fake Anthropic client (no network, no key needed)."""
from types import SimpleNamespace

import categorizer
import db


def test_llm_labels_cached_and_applied_once(con, monkeypatch):
    rows = []
    for i, desc in enumerate(["BOB'S HARDWARE EMPORIUM 0412", "BOB'S HARDWARE EMPORIUM 0977", "ZORBA TAVERNA"]):
        rows.append({"transaction_id": f"t{i}", "account_id": "A", "account_name": "Card",
                     "posted_date": "2026-11-0%d" % (i + 1), "amount": 40.0 + i, "description": desc,
                     "source": "simplefin", **categorizer.classify(desc, 40.0, "credit")})
    db.upsert_transactions(con, rows)

    calls = []

    class FakeMessages:
        def __init__(self, Batch):
            self.Batch = Batch

        def parse(self, **kw):
            calls.append(kw)
            Label = self.Batch.model_fields["labels"].annotation.__args__[0]
            labels = [Label(merchant_key="BOB'S HARDWARE EMPORIUM", merchant_name="Bob's Hardware",
                            category="Home Improvement", spend_type="One-Off"),
                      Label(merchant_key="ZORBA TAVERNA", merchant_name="Zorba Taverna",
                            category="Dining & Takeout", spend_type="Elastic")]
            return SimpleNamespace(stop_reason="end_turn", parsed_output=self.Batch(labels=labels))

    real_init = categorizer.LLMCategorizer.__init__

    def fake_init(self, rules, model=None):
        real_init(self, rules, model)
        self.client = SimpleNamespace(messages=FakeMessages(self.Batch))

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(categorizer.LLMCategorizer, "__init__", fake_init)

    stats = categorizer.categorize_pending(con, use_llm=True)
    assert stats["llm_merchants"] == 2 and stats["still_pending"] == 0
    assert calls[0]["model"] == "claude-haiku-4-5"
    sent = calls[0]["messages"][0]["content"]
    assert "Card" not in sent  # account names never leave the machine
    got = dict(con.execute("SELECT merchant_clean, category FROM transactions").fetchall())
    assert got == {"Bob's Hardware": "Home Improvement", "Zorba Taverna": "Dining & Takeout"}

    # A new charge from a known merchant is served from cache -- no second API call.
    db.upsert_transactions(con, [{"transaction_id": "t9", "account_id": "A", "account_name": "Card",
                                  "posted_date": "2026-11-20", "amount": 12.0, "description": "ZORBA TAVERNA",
                                  "source": "simplefin", **categorizer.classify("ZORBA TAVERNA", 12.0, "credit")}])
    stats = categorizer.categorize_pending(con, use_llm=True)
    assert stats["from_cache"] == 1 and len(calls) == 1
