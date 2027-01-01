"""Tests for Expense Analyzer 0.4.0: Learning, Insights, Recurring & API."""
from __future__ import annotations

import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.repositories.knowledge_repository import InMemoryKnowledgeRepository
from app.services.app_ledger import AppLedgerStore
from app.services.expense_app import BudgetStore
from app.services.insights_engine import compute_financial_insights
from app.services.learning_engine import LearningEngine, LearningError
from app.services.recurring_engine import RecurringEngine

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TEST_KEY = "v040-test-key"
HDR = {"X-API-Key": TEST_KEY}


def test_learning_provenance_versioning_conflict_and_revert(tmp_path: Path) -> None:
    le = LearningEngine(tmp_path / "learn.sqlite", own_aliases=["Secret Owner"])

    # Reject generic descriptors
    for gen in ("ABRECHNUNG KARTE", "PAYONE GmbH", "PayPal", "Lastschrift"):
        with pytest.raises(LearningError):
            le.learn_from_correction("tx-0", gen, gen, "Shopping", "expense")

    # Learn verified rule with alias & provenance (masks IBAN & alias!)
    d1 = le.learn_from_correction(
        source_transaction_id="tx-100",
        original_description="FreshCorner DE89370400440532013000 Secret Owner",
        confirmed_merchant="FreshCorner",
        confirmed_category="Groceries",
        confirmed_transaction_type="expense",
        aliases=["fresh corner city"],
        match_type="alias_exact",
        is_recurring_identity=True,
        confirmed_by="owner",
        reason="Confirmed receipt",
    )
    r1_id = d1["rule"]["rule_id"]
    assert d1["rule"]["status"] == "active" and d1["rule"]["version"] == 1
    assert "DE89370400440532013000" not in json.dumps(d1)
    assert "secret owner" not in json.dumps(d1).lower()

    # Apply to future clean transaction -> matches!
    ev_ok = le.apply_verified_rules({"source_record_id": "tx-201", "amount": 18.50, "payment_direction": "debit", "description": "Fresh Corner City//Berlin/DE"})
    assert ev_ok["applied"] is True and ev_ok["category"] == "Groceries" and ev_ok["rule_id"] == r1_id

    # Safety holds block auto-application on high-value, duplicate, warnings, credit
    assert le.apply_verified_rules({"source_record_id": "tx-202", "amount": 250.0, "payment_direction": "debit", "description": "FreshCorner"})["applied"] is False
    assert le.apply_verified_rules({"source_record_id": "tx-203", "amount": 10.0, "payment_direction": "debit", "description": "FreshCorner", "duplicate_status": "possible_cross_source_duplicate"})["applied"] is False
    assert le.apply_verified_rules({"source_record_id": "tx-204", "amount": 10.0, "payment_direction": "debit", "description": "FreshCorner", "warnings": ["DATE_DISCREPANCY"]})["applied"] is False
    assert le.apply_verified_rules({"source_record_id": "tx-205", "amount": 10.0, "payment_direction": "credit", "description": "FreshCorner"})["applied"] is False

    # Update creates v2, preserves v1; revert creates v3 matching v1
    d2 = le.update_rule(r1_id, "owner", "Changed category", confirmed_category="Shopping")
    assert d2["rule"]["version"] == 2 and d2["rule"]["confirmed_category"] == "Shopping" and len(d2["versions"]) == 2
    d3 = le.revert_rule(r1_id, 1, "owner", "Revert back to Groceries")
    assert d3["rule"]["version"] == 3 and d3["rule"]["confirmed_category"] == "Groceries" and len(d3["versions"]) == 3

    # Prevent stealing alias belonging to another merchant
    le.learn_from_correction("tx-101", "OtherShop", "OtherShop", "Shopping", "expense")
    with pytest.raises(LearningError):
        le.add_verified_alias("othershop", "fresh corner city", "owner", "should fail")

    # Conflicting rule marks BOTH as conflict & blocks auto-application until resolved
    dc = le.learn_from_correction("tx-102", "OtherShop", "OtherShop", "Travel", "expense")
    assert dc["rule"]["status"] == "conflict"
    assert le.apply_verified_rules({"source_record_id": "tx-206", "amount": 15.0, "payment_direction": "debit", "description": "OtherShop"})["applied"] is False
    other_rules = le.list_rules(merchant="OtherShop")
    loser = next(r["rule_id"] for r in other_rules if r["rule_id"] != dc["rule"]["rule_id"])
    le.resolve_conflict(dc["rule"]["rule_id"], [loser], "owner", "Travel confirmed")
    assert le.apply_verified_rules({"source_record_id": "tx-207", "amount": 15.0, "payment_direction": "debit", "description": "OtherShop"})["category"] == "Travel"


def test_recurring_and_insights_engines(tmp_path: Path) -> None:
    txs = [
        {"id": 1, "source_record_id": "r1", "tx_fingerprint": "f1", "flow_type": "expense", "payment_direction": "debit", "amount": 10.0, "transaction_date": "2026-10-01", "extracted_merchant": "StreamBox", "final_category": "Subscriptions"},
        {"id": 2, "source_record_id": "r2", "tx_fingerprint": "f2", "flow_type": "expense", "payment_direction": "debit", "amount": 10.0, "transaction_date": "2026-11-01", "extracted_merchant": "StreamBox", "final_category": "Subscriptions"},
        {"id": 3, "source_record_id": "r3", "tx_fingerprint": "f3", "flow_type": "expense", "payment_direction": "debit", "amount": 13.0, "transaction_date": "2026-12-01", "extracted_merchant": "StreamBox", "final_category": "Subscriptions"},
        {"id": 4, "source_record_id": "r4", "tx_fingerprint": "f4", "flow_type": "expense", "payment_direction": "debit", "amount": 20.0, "transaction_date": "2026-11-10", "extracted_merchant": "SuperMart", "final_category": "Groceries"},
        {"id": 5, "source_record_id": "r5", "tx_fingerprint": "f5", "flow_type": "expense", "payment_direction": "debit", "amount": 22.0, "transaction_date": "2026-11-20", "extracted_merchant": "SuperMart", "final_category": "Groceries"},
        {"id": 6, "source_record_id": "r6", "tx_fingerprint": "f6", "flow_type": "expense", "payment_direction": "debit", "amount": 85.0, "transaction_date": "2026-12-10", "extracted_merchant": "SuperMart", "final_category": "Groceries"},
        {"id": 7, "source_record_id": "r7", "tx_fingerprint": "f7", "flow_type": "income", "payment_direction": "credit", "amount": 1000.0, "transaction_date": "2026-12-01", "extracted_merchant": "Employer", "final_category": "Income"},
    ]
    rec_eng = RecurringEngine(tmp_path / "rec.sqlite")
    ov = rec_eng.sync_from_transactions(txs, ref_date_iso="2026-12-26")
    assert len(ov["active_series"]) == 1
    assert len(ov["upcoming_7d"]) == 1          # due 2026-12-31 (5 days away!)
    assert len(ov["price_alerts"]) == 1         # €10 -> €13 (+30%, >=€2!)
    assert rec_eng.set_status("rec:streambox", "confirmed")["status"] == "confirmed"

    ins = compute_financial_insights(txs, ov["active_series"], ref_date_iso="2026-12-26")
    assert ins["current_spend_eur"] == 98.0
    assert ins["previous_spend_eur"] == 52.0
    assert ins["savings_rate_pct"] == 90.2
    assert ins["recurring_monthly_burn_eur"] == 13.0
    assert len(ins["anomalies"]) == 1           # SuperMart €85 spike vs median €22!


def test_v040_api_routes(tmp_path: Path) -> None:
    repo = InMemoryKnowledgeRepository.from_json_file(FIXTURES / "synthetic_knowledge.json")
    app = create_app(repository=repo, api_key=TEST_KEY)
    db = tmp_path / "app.sqlite"
    app.state.budget_store = BudgetStore(db)
    app.state.ledger_store = AppLedgerStore(db)
    app.state.learning_engine = LearningEngine(db)
    app.state.recurring_engine = RecurringEngine(db)
    c = TestClient(app)

    assert c.get("/v1/app/learning/rules").status_code == 401
    r = c.post("/v1/app/learning/learn", headers=HDR, json={
        "source_transaction_id": "t-1", "original_description": "LocalBakery",
        "confirmed_merchant": "LocalBakery", "confirmed_category": "Dining & Coffee",
    })
    assert r.status_code == 200
    rid = r.json()["rule"]["rule_id"]
    assert len(c.get("/v1/app/learning/rules?merchant=bakery", headers=HDR).json()["rules"]) == 1
    assert c.post("/v1/app/learning/evaluate", headers=HDR, json={"transaction": {"source_record_id": "t-2", "amount": 4.5, "payment_direction": "debit", "description": "LocalBakery"}}).json()["applied"] is True
    assert c.post(f"/v1/app/learning/rules/{rid}/disable", headers=HDR, json={"actor": "owner", "reason": "pause"}).json()["rule"]["status"] == "disabled"
    assert c.post("/v1/app/learning/evaluate", headers=HDR, json={"transaction": {"source_record_id": "t-3", "amount": 4.5, "payment_direction": "debit", "description": "LocalBakery"}}).json()["applied"] is False
    assert c.post("/v1/app/insights", headers=HDR, json={"transactions": []}).status_code == 200
    assert c.get("/v1/app/recurring", headers=HDR).status_code == 200
