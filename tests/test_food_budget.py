import pytest

from app.services.dashboard_chart import compute_dashboard_data
from app.services.expense_app import BudgetStore, build_report, compute_budget_report


def tx(i, amount, category, status="user_confirmed", **extra):
    row = {
        "id": i, "source_record_id": f"food-{i}", "tx_fingerprint": f"food-fp-{i}",
        "flow_type": "expense", "payment_direction": "debit", "amount": amount,
        "amount_base": amount, "currency": "EUR", "transaction_date": "2026-12-29",
        "extracted_merchant": "Merchant", "final_category": category, "review_status": status,
    }
    row.update(extra)
    return row


def test_only_confirmed_groceries_and_eating_out_count(tmp_path):
    budgets = BudgetStore(tmp_path / "b.sqlite").get_all()
    rows = [
        tx(1, 10, "Groceries"),
        tx(2, 5, "Dining & Coffee", "auto_categorized"),
        tx(3, 4, "Dining"),
        tx(4, 100, "Groceries", "pending_clarification"),
        tx(5, 100, "Uncategorized"),
        tx(6, 100, None, "pending_clarification", suggested_category="Groceries"),
        tx(7, 100, "Groceries", "duplicate"),
        tx(8, 100, "Groceries", flow_type="own_transfer", is_own_transfer=True),
        tx(9, 100, "Groceries", flow_type="income"),
        tx(10, 100, "Groceries", flow_type="refund"),
    ]
    for i, c in enumerate(["Rent & Housing", "Family support", "Shopping", "Transport", "Subscriptions", "Lent / personal transfer", "Saved / invested", "Other"], 20):
        rows.append(tx(i, 100, c))
    b = compute_budget_report(rows, budgets, "2026-12-30")
    assert b["weekly"]["spent_eur"] == 19
    assert b["monthly"]["spent_eur"] == 19
    assert b["weekly"]["limit_eur"] == 30
    assert b["monthly"]["limit_eur"] == 130
    chart = compute_dashboard_data(rows, {}, "2026-12-30")
    assert chart["week_food"] == 19 and chart["month_food"] == 19
    assert chart["month_spent"] > 19
    for period in ("daily", "weekly", "monthly"):
        assert "Food Budget" in build_report(period, rows, budgets, "2026-12-30")["text_html"]

    rows[3]["review_status"] = "user_confirmed"
    assert compute_budget_report(rows, budgets, "2026-12-30")["weekly"]["status"] == "critical"


@pytest.mark.parametrize("amount,status", [(23.99, "ok"), (24, "warning"), (29.99, "warning"), (30, "critical")])
def test_food_budget_thresholds(tmp_path, amount, status):
    budgets = BudgetStore(tmp_path / "b.sqlite").get_all()
    assert compute_budget_report([tx(1, amount, "Groceries")], budgets, "2026-12-30")["weekly"]["status"] == status


def test_legacy_category_budgets_ignored(tmp_path):
    store = BudgetStore(tmp_path / "legacy.sqlite")
    with store._conn() as c:
        c.execute("INSERT INTO budgets VALUES ('category:Shopping', 5, 80, 100, '2026-01-01')")
    budgets = store.get_all()
    assert budgets["categories"] == {}
    budgets["categories"] = {"Shopping": {"limit_eur": 5, "warn_pct": 80, "critical_pct": 100}}
    assert compute_budget_report([tx(1, 10, "Shopping")], budgets, "2026-12-30")["categories"] == {}


def test_digest_uses_forwarded_budget_settings(tmp_path):
    from app.api.app_routes import TxSnapshotRequest, _budgets_for_snapshot
    from app.main import create_app
    from starlette.requests import Request

    app = create_app(api_key="test")
    app.state.budget_store = BudgetStore(tmp_path / "b.sqlite")
    request = Request({"type": "http", "app": app, "headers": []})
    body = TxSnapshotRequest(transactions=[], budget_settings={
        "weekly_budget_limit": "31", "monthly_budget_limit": "135",
        "budget_warn_pct": "80", "budget_critical_pct": "100",
    })
    b = _budgets_for_snapshot(request, body)
    assert b["weekly"]["limit_eur"] == 31
    assert b["monthly"]["limit_eur"] == 135
    assert app.state.budget_store.get_all()["monthly"]["limit_eur"] == 135
