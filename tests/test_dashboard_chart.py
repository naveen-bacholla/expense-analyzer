"""Tests for the Telegram dashboard chart renderer and endpoint."""
from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services.dashboard_chart import compute_dashboard_data, render_dashboard_png


def _tx(i, date, amount, flow="expense", status="auto_categorized", cat="Groceries", **extra):
    row = {
        "id": i,
        "source_record_id": f"syn-{i}",
        "tx_fingerprint": f"fp-{i}",
        "flow_type": flow,
        "review_status": status,
        "final_category": cat,
        "transaction_date": date,
        "amount": amount,
        "amount_base": amount,
        "payment_direction": "debit",
    }
    row.update(extra)
    return row


SAMPLE = [
    _tx(1, "2026-12-29", 12.5),
    _tx(2, "2026-12-30", 7.25, status="user_confirmed", cat="Dining"),
    _tx(3, "2026-12-28", 40.0, status="pending_clarification", cat="Uncategorized"),
    _tx(4, "2026-12-15", 55.0, cat="Shopping"),
    _tx(5, "2026-12-10", 1500.0, flow="income", status="excluded_non_expense", cat="Income"),
    _tx(6, "2026-11-05", 80.0, cat="Utilities"),
    _tx(7, "2026-10-05", 30.0),
    _tx(8, "2026-12-02", 9.0, flow="refund", status="excluded_non_expense", cat="Refund"),
    _tx(9, "2026-12-03", 20.0, is_own_transfer=True),
    _tx(1, "2026-12-29", 12.5),  # duplicate id/source -> ignored
]


def test_filters_match_text_dashboard():
    d = compute_dashboard_data(SAMPLE, {"weekly_budget_limit": "20", "monthly_budget_limit": None}, "2026-12-30")
    # Week Mon 28 - Sun 3 Jan: 12.5 + 7.25 + pending 40. All money out is included.
    assert d["week_spent"] == pytest.approx(59.75)
    assert d["month_spent"] == pytest.approx(114.75)
    assert d["weekly_limit"] == 20.0  # explicit caller setting
    assert d["monthly_limit"] == 130.0
    assert d["week_food"] == pytest.approx(19.75)
    assert d["month_food"] == pytest.approx(19.75)
    cats = dict(d["categories"])
    assert cats["Groceries"] == pytest.approx(12.5)
    assert cats["Uncategorized"] == pytest.approx(40.0)
    assert "Pending review" not in cats
    months = {m.isoformat()[:7]: v for m, v in d["months"]}
    assert months["2026-11"] == pytest.approx(80.0)
    assert months["2026-10"] == pytest.approx(30.0)
    assert len(d["daily"]) == 30


def test_render_png_signature_and_empty():
    png = render_dashboard_png(SAMPLE, {"weekly_budget_limit": 20}, "2026-12-30")
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png) > 10000
    empty = render_dashboard_png([], {}, "2026-12-30")
    assert empty[:8] == b"\x89PNG\r\n\x1a\n"


def test_endpoint_requires_key_and_returns_png(monkeypatch):
    with TestClient(app) as client:
        monkeypatch.setattr(app.state, "api_key", "test-key-dashboard")
        r = client.post("/v1/app/dashboard/chart.png", json={"transactions": SAMPLE})
        assert r.status_code == 401
        r = client.post(
            "/v1/app/dashboard/chart.png",
            json={"transactions": SAMPLE, "settings": {"weekly_budget_limit": "20"}, "reference_date": "2026-12-30"},
            headers={"X-API-Key": "test-key-dashboard"},
        )
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/png"
        assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
        bad = client.post(
            "/v1/app/dashboard/chart.png",
            json={"transactions": [], "reference_date": "not-a-date"},
            headers={"X-API-Key": "test-key-dashboard"},
        )
        assert bad.status_code == 400
