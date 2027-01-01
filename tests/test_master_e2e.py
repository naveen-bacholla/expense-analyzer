"""Master end-to-end test suite covering the complete Expense Analyzer application layer.

Runs strictly against isolated temp SQLite files and synthetic records — NEVER touches
production n8n SQLite, real bank data, or external services.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pilot"))
sys.path.insert(0, str(ROOT / "automation"))

from app.main import create_app
from app.repositories.knowledge_repository import InMemoryKnowledgeRepository
from app.services.app_ledger import AppLedgerStore
from app.services.expense_app import (
    BudgetStore,
    build_report,
    compute_budget_report,
    detect_recurring_expenses,
    render_telegram_screen,
    validate_manual_entry,
)
from pilot_manager import PilotManager
from automation_policy import AutomationPolicyEngine, DEFAULT_CONFIG

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TEST_KEY = "master-e2e-test-key"
HDR = {"X-API-Key": TEST_KEY}

SYNTH_LEDGER = [
    {"id": 1, "source_record_id": "s:1", "tx_fingerprint": "fp1", "flow_type": "expense", "payment_direction": "debit", "amount": 18.0, "currency": "EUR", "transaction_date": "2026-12-22", "extracted_merchant": "FreshMart", "final_category": "Groceries", "review_status": "user_confirmed"},
    # Duplicate candidate (must NOT be double-counted in budget/report totals!)
    {"id": 2, "source_record_id": "s:2", "tx_fingerprint": "fp2", "flow_type": "expense", "payment_direction": "debit", "amount": 18.0, "currency": "EUR", "transaction_date": "2026-12-22", "extracted_merchant": "FreshMart", "final_category": "Groceries", "review_status": "pending_clarification", "duplicate_status": "possible_cross_source_duplicate"},
    # Income (must NOT count as expense!)
    {"id": 3, "source_record_id": "s:3", "tx_fingerprint": "fp3", "flow_type": "income", "payment_direction": "credit", "amount": 1500.0, "currency": "EUR", "transaction_date": "2026-12-01", "extracted_merchant": "Employer GmbH", "final_category": "Income", "review_status": "user_confirmed"},
    # Refund & own transfer (must NOT count as expense!)
    {"id": 4, "source_record_id": "s:4", "tx_fingerprint": "fp4", "flow_type": "refund", "payment_direction": "credit", "amount": 25.0, "currency": "EUR", "transaction_date": "2026-12-10", "extracted_merchant": "Shop", "final_category": "Shopping", "review_status": "user_confirmed"},
    {"id": 5, "source_record_id": "s:5", "tx_fingerprint": "fp5", "flow_type": "own_transfer", "payment_direction": "debit", "amount": 300.0, "currency": "EUR", "transaction_date": "2026-12-12", "extracted_merchant": "Secret Owner", "final_category": "Uncategorized", "review_status": "user_confirmed"},
    # Recurring monthly subscription (3 months, ~30d apart)
    {"id": 6, "source_record_id": "s:6", "tx_fingerprint": "fp6", "flow_type": "expense", "payment_direction": "debit", "amount": 19.99, "currency": "EUR", "transaction_date": "2026-10-05", "extracted_merchant": "CloudSub", "final_category": "Subscriptions", "review_status": "user_confirmed"},
    {"id": 7, "source_record_id": "s:7", "tx_fingerprint": "fp7", "flow_type": "expense", "payment_direction": "debit", "amount": 19.99, "currency": "EUR", "transaction_date": "2026-11-05", "extracted_merchant": "CloudSub", "final_category": "Subscriptions", "review_status": "user_confirmed"},
    {"id": 8, "source_record_id": "s:8", "tx_fingerprint": "fp8", "flow_type": "expense", "payment_direction": "debit", "amount": 19.99, "currency": "EUR", "transaction_date": "2026-12-05", "extracted_merchant": "CloudSub", "final_category": "Subscriptions", "review_status": "user_confirmed"},
    # Pending unresolved item
    {"id": 9, "source_record_id": "s:9", "tx_fingerprint": "fp9", "flow_type": "unknown", "payment_direction": "debit", "amount": 42.0, "currency": "EUR", "transaction_date": "2026-12-23", "extracted_merchant": "MysteryKiosk", "final_category": "Uncategorized", "review_status": "pending_clarification"},
]


@pytest.fixture()
def app_client(tmp_path: Path) -> TestClient:
    repo = InMemoryKnowledgeRepository.from_json_file(FIXTURES / "synthetic_knowledge.json")
    app = create_app(repository=repo, api_key=TEST_KEY)
    app.state.budget_store = BudgetStore(tmp_path / "budgets.sqlite")
    app.state.ledger_store = AppLedgerStore(tmp_path / "budgets.sqlite", own_aliases=repo.get_own_account_aliases())
    app.state.pilot_manager = PilotManager(tmp_path / "pilot.sqlite", own_aliases=repo.get_own_account_aliases())
    cfg_p = tmp_path / "auto.json"
    cfg_p.write_text(json.dumps(DEFAULT_CONFIG), encoding="utf-8")
    app.state.automation_engine = AutomationPolicyEngine(cfg_p, tmp_path / "auto.jsonl")
    return TestClient(app)


def test_budgets_weekly_monthly_category_and_dup_exclusion(tmp_path: Path) -> None:
    store = BudgetStore(tmp_path / "b.sqlite")
    store.set_budget("weekly", 20.0, warn_pct=80.0, critical_pct=100.0)
    store.set_budget("monthly", 100.0, warn_pct=80.0, critical_pct=100.0)
    with pytest.raises(ValueError, match="category budgets are disabled"):
        store.set_budget("category", 15.0, category="Groceries")
    dining = {"id": 10, "source_record_id": "s:10", "tx_fingerprint": "fp10", "flow_type": "expense", "payment_direction": "debit", "amount": 19.99, "currency": "EUR", "transaction_date": "2026-12-05", "extracted_merchant": "Cafe", "final_category": "Dining & Coffee", "review_status": "auto_categorized"}
    # The subscription remains recorded, but only dining and groceries count toward the budget.
    rep = compute_budget_report(SYNTH_LEDGER + [dining], store.get_all(), ref_date_iso="2026-12-26")
    # 2026-12-26 is Sat of W52 (Mon 2026-12-21..Sun 2026-12-27): only s:1 €18.00 counts (s:2 duplicate skipped!)
    assert rep["iso_week"] == "2026-W52"
    assert rep["duplicates_excluded"] == 1
    assert rep["weekly"]["spent_eur"] == 18.0
    assert rep["weekly"]["status"] == "warning"  # 90% >= 80%
    assert rep["monthly"]["spent_eur"] == 37.99    # €18 + €19.99 dining (subscription, income, refund, own_transfer, dup excluded!)
    assert rep["monthly"]["status"] == "ok"
    assert rep["categories"] == {}


def test_all_reports_and_recurring_detection(tmp_path: Path) -> None:
    budgets = BudgetStore(tmp_path / "b.sqlite").get_all()
    for period in ("daily", "weekly", "monthly", "categories", "merchants", "income_vs_expense", "recurring", "review_summary"):
        r = build_report(period, SYNTH_LEDGER, budgets, ref_date_iso="2026-12-22", own_aliases=["Demo Owner"])
        assert "text_html" in r and len(r["text_html"]) > 10
    rec = detect_recurring_expenses(SYNTH_LEDGER)
    assert len(rec) == 1 and rec[0]["merchant"] == "CloudSub" and rec[0]["cadence"] == "monthly" and rec[0]["occurrences"] == 3


def test_manual_expense_and_income_validation() -> None:
    exp = validate_manual_entry("expense", 12.50, "groceries freshmart", date_iso="2026-12-26")
    assert exp["payment_direction"] == "debit" and exp["final_category"] == "Groceries"
    assert "€12.50" in exp["confirmation_html"]
    inc = validate_manual_entry("income", 1500.00, "salary monthly", date_iso="2026-12-01")
    assert inc["payment_direction"] == "credit" and inc["flow_type"] == "income"
    assert "€1 500.00" in inc["confirmation_html"]


def test_telegram_all_8_button_screens(tmp_path: Path) -> None:
    budgets = BudgetStore(tmp_path / "b.sqlite").get_all()
    auto = {"enabled": False, "global_kill_switch": True}
    for btn in ("📊 Dashboard", "🔍 Review Transactions", "➕ Add Expense", "💰 Add Income", "🎯 Budgets", "📈 Reports", "⚙️ Settings", "❓ Help"):
        out = render_telegram_screen(btn, SYNTH_LEDGER, budgets, auto, ref_date_iso="2026-12-26")
        assert len(out["keyboard"]) == 4
        assert "{" not in out["reply_html"]  # no raw technical JSON in user-facing replies!


def test_app_api_full_lifecycle_and_auth(app_client: TestClient) -> None:
    # Auth required
    assert app_client.get("/v1/app/budgets").status_code == 401
    assert app_client.get("/v1/app/budgets", headers={"X-API-Key": "wrong"}).status_code == 403

    # Budgets API
    r_b = app_client.put("/v1/app/budgets", headers=HDR, json={"scope": "monthly", "limit_eur": 300})
    assert r_b.status_code == 200 and r_b.json()["monthly"]["limit_eur"] == 300.0

    # Dashboard & reports API
    assert app_client.post("/v1/app/dashboard", headers=HDR, json={"transactions": SYNTH_LEDGER, "reference_date": "2026-12-26"}).status_code == 200
    assert app_client.post("/v1/app/reports/recurring", headers=HDR, json={"transactions": SYNTH_LEDGER}).status_code == 200

    # Pilot review lifecycle API
    sub = app_client.post("/v1/app/review/submit", headers=HDR, json={
        "source_record_id": "api-r1",
        "original_transaction": {"amount": 20.0, "description": "FreshMart DE89370400440532013000 Demo Owner", "payment_method": "card"},
        "engine_suggestion": {"merchant_status": "resolved_exact", "merchant_display_name": "FreshMart", "engine_transaction_type": "expense", "proposed_category": "Groceries", "duplicate_status": "unique", "recommendation": "accept_suggestion", "warnings": []},
    })
    assert sub.status_code == 200
    assert "DE89370400440532013000" not in sub.text
    assert "demo owner" not in sub.text.lower()
    assert app_client.post("/v1/app/review/approve", headers=HDR, json={"source_record_id": "api-r1", "reviewer": "owner", "tx_type": "expense", "category": "Groceries", "merchant": "FreshMart", "reason": "ok"}).status_code == 200
    assert app_client.post("/v1/app/review/reverse", headers=HDR, json={"source_record_id": "api-r1", "reviewer": "owner", "reason": "undo"}).json()["human_decision"]["decision_status"] == "reversed"
    assert app_client.post("/v1/app/review/emergency-stop", headers=HDR, json={"actor": "owner", "reason": "halt"}).json()["emergency_stopped"] is True
    assert app_client.post("/v1/app/review/approve", headers=HDR, json={"source_record_id": "api-r1", "reviewer": "owner", "tx_type": "expense", "category": "Groceries", "merchant": "FreshMart", "reason": "blocked"}).status_code == 400

    # Automation remains strictly disabled & kill-switch ON
    ast = app_client.get("/v1/app/automation/status", headers=HDR).json()
    assert ast["config"]["enabled"] is False and ast["config"]["global_kill_switch"] is True
    aev = app_client.post("/v1/app/automation/evaluate", headers=HDR, json={
        "transaction": {"source_record_id": "a1", "amount": 10.0},
        "suggestion": {"proposed_category": "Groceries", "engine_transaction_type": "expense", "recommendation": "accept_suggestion", "duplicate_status": "unique", "merchant_status": "resolved_exact", "warnings": []},
    }).json()
    assert aev["action"] == "BLOCKED_BY_POLICY" and aev["writes_to_production"] is False
