"""End-to-end integration tests for Expense Analyzer 0.5.0.

Covers all connected 0.5.0 journeys using isolated temporary SQLite databases
and synthetic fixtures only (zero production database or Telegram mutations).
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.models.transaction import TransactionRequest
from app.policies.taxonomy import MerchantResolutionStatus, Recommendation
from app.repositories.knowledge_repository import InMemoryKnowledgeRepository
from app.services.app_ledger import AppLedgerStore
from app.services.assistant_qa import answer_financial_question
from app.services.expense_app import BudgetStore
from app.services.insights_engine import compute_financial_insights
from app.services.learning_engine import LearningEngine
from app.services.notification_hub import NotificationHub
from app.services.pipeline import TransactionIntelligencePipeline
from app.services.recurring_engine import RecurringEngine

FIXTURES = Path(__file__).resolve().parent / "fixtures"
TEST_KEY = "v050-test-key"
HDR = {"X-API-Key": TEST_KEY}


def _make_pipe(tmp_path: Path, own_aliases: list[str] | None = None):
    repo = InMemoryKnowledgeRepository.from_json_file(FIXTURES / "synthetic_knowledge.json")
    le = LearningEngine(tmp_path / "learn.sqlite", own_aliases=own_aliases or [])
    pipe = TransactionIntelligencePipeline(repo, learning_engine=le)
    return repo, le, pipe


def _make_req(
    source_channel: str,
    source_record_id: str,
    description: str,
    counterparty: str = "",
    amount: float = 18.40,
    direction: str = "debit",
    tx_date: str = "2026-12-26",
    payment_method: str = "card",
) -> TransactionRequest:
    return TransactionRequest(
        source_channel=source_channel,
        source_provider="deutsche_bank_de",
        source_record_id=source_record_id,
        payment_direction=direction,
        amount=amount,
        currency="EUR",
        transaction_date=tx_date,
        booking_date=tx_date,
        counterparty_name=counterparty or None,
        description=description,
        payment_method=payment_method,
    )


def test_gmail_and_csv_receive_verified_learning_rule(tmp_path: Path) -> None:
    """Gmail and CSV incoming transactions both receive verified LearningEngine rules via pipeline."""
    _, le, pipe = _make_pipe(tmp_path)

    # First, unrecognized merchant enters review
    before = pipe.analyze_one(
        _make_req("gmail", "gmail:pre-1", "FreshCorner Markt//Berlin/DE", "FreshCorner Markt", 14.20)
    )
    assert before.merchant.status == MerchantResolutionStatus.UNRESOLVED
    assert before.recommendation == Recommendation.REQUEST_CLARIFICATION

    # Human confirms correction -> creates verified deterministic rule
    learned = le.learn_from_correction(
        source_transaction_id="tx-900",
        original_description="FreshCorner Markt//Berlin/DE",
        confirmed_merchant="FreshCorner Markt",
        confirmed_category="Groceries",
        confirmed_transaction_type="expense",
        aliases=["freshcorner berlin"],
        match_type="alias_exact",
        confirmed_by="owner",
        reason="Owner confirmed grocery receipt",
    )
    rid = learned["rule"]["rule_id"]

    # Future Gmail transaction matches verified rule
    res_gmail = pipe.analyze_one(
        _make_req("gmail", "gmail:post-1", "FreshCorner Berlin//Berlin/DE", "FreshCorner", 19.80)
    )
    assert res_gmail.merchant.status == MerchantResolutionStatus.RESOLVED_EXACT
    assert res_gmail.merchant.display_name == "FreshCorner Markt"
    assert res_gmail.classification.category == "Groceries"
    assert str(res_gmail.merchant.resolution_method).startswith(f"learned_rule:{rid}:v1")
    assert res_gmail.recommendation == Recommendation.ACCEPT_SUGGESTION
    assert any(ev.source.startswith(f"learned_rule:{rid}:v1") for ev in res_gmail.evidence)

    # Future CSV transaction matches verified rule
    res_csv = pipe.analyze_one(
        _make_req("csv_import", "csv:post-2", "FreshCorner Markt Filiale 2", "FreshCorner Markt", 22.10)
    )
    assert res_csv.merchant.status == MerchantResolutionStatus.RESOLVED_EXACT
    assert res_csv.classification.category == "Groceries"
    assert res_csv.recommendation == Recommendation.ACCEPT_SUGGESTION

    # Match provenance recorded ONLY when rule survived dup & conflict checks
    detail = le.get_rule_detail(rid)
    matched_ids = {m["transaction_id"] for m in detail["matches"]}
    assert "gmail:post-1" in matched_ids
    assert "csv:post-2" in matched_ids


def test_conflicting_rules_held_in_pipeline(tmp_path: Path) -> None:
    """Conflicting verified rules mark merchant AMBIGUOUS and abstain (never auto-apply)."""
    _, le, pipe = _make_pipe(tmp_path)
    le.learn_from_correction("tx-1", "CornerStop", "CornerStop", "Groceries", "expense")
    r2 = le.learn_from_correction("tx-2", "CornerStop", "CornerStop", "Shopping", "expense")
    assert r2["rule"]["status"] == "conflict"

    res = pipe.analyze_one(_make_req("csv_import", "csv:conf-1", "CornerStop Berlin", "CornerStop", 12.00))
    assert res.merchant.status == MerchantResolutionStatus.AMBIGUOUS
    assert res.recommendation == Recommendation.ABSTAIN
    assert any("CONFLICTING_LEARNED_RULES" in w for w in res.warnings)
    assert res.classification.category is None


def test_safety_holds_block_learned_rule_in_pipeline(tmp_path: Path) -> None:
    """High-value (>=€200) or credit/warning transactions are NOT auto-applied by learned rules."""
    _, le, pipe = _make_pipe(tmp_path)
    le.learn_from_correction("tx-1", "QuickBio", "QuickBio", "Groceries", "expense")

    hi = pipe.analyze_one(_make_req("gmail", "gmail:hi-1", "QuickBio Berlin", "QuickBio", 250.00))
    assert hi.merchant.status == MerchantResolutionStatus.UNRESOLVED
    assert hi.recommendation != Recommendation.ACCEPT_SUGGESTION


def test_rule_lifecycle_disable_enable_update_revert(tmp_path: Path) -> None:
    """Rule disable, re-enable, update version history, and revert all affect pipeline cleanly."""
    _, le, pipe = _make_pipe(tmp_path)
    rid = le.learn_from_correction("tx-1", "CafeLuna", "CafeLuna", "Dining & Coffee", "expense")["rule"]["rule_id"]

    # Disable -> no longer matches pipeline
    le.set_rule_status(rid, "disabled", "owner", "pause rule")
    off = pipe.analyze_one(_make_req("csv_import", "csv:off", "CafeLuna", "CafeLuna", 4.50))
    assert off.merchant.status == MerchantResolutionStatus.UNRESOLVED

    # Re-enable -> matches again
    le.set_rule_status(rid, "active", "owner", "resume rule")
    on = pipe.analyze_one(_make_req("csv_import", "csv:on", "CafeLuna", "CafeLuna", 4.50))
    assert on.classification.category == "Dining & Coffee"

    # Update -> v4 Shopping (disable=v2, re-enable=v3, update=v4)
    le.update_rule(rid, "owner", "temporarily shopping", confirmed_category="Shopping")
    v4 = pipe.analyze_one(_make_req("csv_import", "csv:v4", "CafeLuna", "CafeLuna", 4.50))
    assert v4.classification.category == "Shopping"
    assert "v4" in str(v4.merchant.resolution_method)

    # Revert -> v5 back to v1 Dining & Coffee
    d5 = le.revert_rule(rid, 1, "owner", "restore original")
    assert d5["rule"]["version"] == 5 and len(d5["versions"]) == 5
    v5 = pipe.analyze_one(_make_req("csv_import", "csv:v5", "CafeLuna", "CafeLuna", 4.50))
    assert v5.classification.category == "Dining & Coffee"
    assert "v5" in str(v5.merchant.resolution_method)


def test_recurring_anomaly_insights_and_all_nine_assistant_intents(tmp_path: Path) -> None:
    """Recurring price spike surfaces in insights; assistant Q&A answers all 9 financial questions."""
    txs = [
        {"id": 1, "source_record_id": "r1", "tx_fingerprint": "f1", "flow_type": "expense", "payment_direction": "debit", "amount": 15.0, "transaction_date": "2026-10-05", "extracted_merchant": "CloudMusic", "final_category": "Subscriptions"},
        {"id": 2, "source_record_id": "r2", "tx_fingerprint": "f2", "flow_type": "expense", "payment_direction": "debit", "amount": 15.0, "transaction_date": "2026-11-05", "extracted_merchant": "CloudMusic", "final_category": "Subscriptions"},
        {"id": 3, "source_record_id": "r3", "tx_fingerprint": "f3", "flow_type": "expense", "payment_direction": "debit", "amount": 22.0, "transaction_date": "2026-12-05", "extracted_merchant": "CloudMusic", "final_category": "Subscriptions"},
        {"id": 4, "source_record_id": "r4", "tx_fingerprint": "f4", "flow_type": "expense", "payment_direction": "debit", "amount": 20.0, "transaction_date": "2026-12-26", "extracted_merchant": "FreshMart", "final_category": "Groceries", "review_status": "user_confirmed"},
        {"id": 5, "source_record_id": "r5", "tx_fingerprint": "f5", "flow_type": "expense", "payment_direction": "debit", "amount": 45.0, "transaction_date": "2026-12-20", "extracted_merchant": "MysteryShop", "final_category": "Uncategorized", "review_status": "pending_clarification"},
        {"id": 6, "source_record_id": "r6", "tx_fingerprint": "f6", "flow_type": "expense", "payment_direction": "debit", "amount": 18.0, "transaction_date": "2026-12-10", "extracted_merchant": "GymFit", "final_category": "Health"},
        {"id": 7, "source_record_id": "r7", "tx_fingerprint": "f7", "flow_type": "expense", "payment_direction": "debit", "amount": 18.0, "transaction_date": "2026-11-10", "extracted_merchant": "GymFit", "final_category": "Health"},
        {"id": 8, "source_record_id": "r8", "tx_fingerprint": "f8", "flow_type": "expense", "payment_direction": "debit", "amount": 18.0, "transaction_date": "2026-10-10", "extracted_merchant": "GymFit", "final_category": "Health"},
    ]
    budgets = {
        "currency": "EUR", "timezone": "Europe/Berlin", "week_start": "monday",
        "weekly": {"limit_eur": 50.0, "warn_pct": 80.0, "critical_pct": 100.0},
        "monthly": {"limit_eur": 100.0, "warn_pct": 80.0, "critical_pct": 100.0},
        "categories": {},
    }
    rec_eng = RecurringEngine(tmp_path / "rec.sqlite")
    # Sync with ref date 2026-12-28 -> CloudMusic next ~2027-01-04 (7d) and price spike alert
    ov = rec_eng.sync_from_transactions(txs, ref_date_iso="2026-12-28")
    assert len(ov["price_alerts"]) == 1
    assert ov["price_alerts"][0]["merchant_name"] == "CloudMusic"

    ins = compute_financial_insights(txs, ov["active_series"], ref_date_iso="2026-12-26")
    assert ins["current_spend_eur"] == 105.0  # 22 + 20 + 45 + 18 in Dec 2026
    assert ins["recurring_monthly_burn_eur"] == 40.0
    assert len(ov["price_alerts"]) == 1

    # Add a bill due inside current month (ref 2026-12-01 -> CloudMusic due 2026-12-05) for forecast test
    ov_early = rec_eng.sync_from_transactions(txs[:3], ref_date_iso="2026-12-01")
    # Synthetic active series due 2026-12-29 inside December
    rec_with_pred = {
        **ov,
        "active_series": ov["active_series"] + [{
            "series_id": "rec:rent_sim",
            "merchant_name": "SimRent", "category": "Dining & Coffee",
            "last_amount_eur": 80.0,
            "next_expected_date": "2026-12-29",
            "days_until_due": 3,
        }],
        "upcoming_7d": ov["upcoming_7d"] + [{
            "series_id": "rec:rent_sim",
            "merchant_name": "SimRent", "category": "Dining & Coffee",
            "last_amount_eur": 80.0,
            "next_expected_date": "2026-12-29",
            "days_until_due": 3,
        }],
    }

    q1 = answer_financial_question("How much did I spend today?", txs, budgets, rec_with_pred, "2026-12-26")
    assert q1["intent"] == "spend_today" and "20" in q1["reply_html"]

    q2 = answer_financial_question("How much did I spend this week?", txs, budgets, rec_with_pred, "2026-12-26")
    assert q2["intent"] == "spend_week"

    q3 = answer_financial_question("How much budget remains?", txs, budgets, rec_with_pred, "2026-12-26")
    assert q3["intent"] == "budget_and_forecast" and "PREDICTED" in q3["reply_html"]

    extra_food = {"id": 9, "source_record_id": "r9", "tx_fingerprint": "f9", "flow_type": "expense", "payment_direction": "debit", "amount": 1.0, "transaction_date": "2026-12-26", "extracted_merchant": "FreshMart", "final_category": "Groceries", "review_status": "user_confirmed"}
    q4 = answer_financial_question("Am I likely to exceed my budget?", txs + [extra_food], budgets, rec_with_pred, "2026-12-26")
    assert q4["intent"] == "budget_and_forecast" and q4["likely_exceed"] is True
    assert q4["predicted_upcoming_eur"] == 80.0
    assert q4["projected_month_total_eur"] == 101.0

    q5 = answer_financial_question("What are my next expected payments?", txs, budgets, rec_with_pred, "2026-12-26")
    assert q5["intent"] == "next_expected_payments" and "PREDICTED" in q5["reply_html"] and "SimRent" in q5["reply_html"]

    q6 = answer_financial_question("Which recurring payments changed?", txs, budgets, rec_with_pred, "2026-12-26")
    assert q6["intent"] == "recurring_changed" and "CloudMusic" in q6["reply_html"]

    q7 = answer_financial_question("Which transactions need attention?", txs, budgets, rec_with_pred, "2026-12-26")
    assert q7["intent"] == "needs_attention" and q7["pending_count"] == 1 and "MysteryShop" in q7["reply_html"]

    q8 = answer_financial_question("Which merchants are still unknown?", txs, budgets, rec_with_pred, "2026-12-26")
    assert q8["intent"] == "unknown_merchants" and "MysteryShop" in q8["merchants"]

    q9 = answer_financial_question("Which categories are consuming the most money?", txs, budgets, rec_with_pred, "2026-12-26")
    assert q9["intent"] == "top_categories" and q9["top_categories"][0]["category"] == "Uncategorized"
    assert any(c["category"] == "Subscriptions" for c in q9["top_categories"])


def test_notification_hub_schedule_dst_dedup_and_retry(tmp_path: Path) -> None:
    """Daily 20:00 & weekly Sun 19:00 Europe/Berlin windows (winter CET + summer CEST), dedup, backoff, dead-letter."""
    hub = NotificationHub(tmp_path / "notif.sqlite")
    txs = [{"id": 1, "flow_type": "expense", "payment_direction": "debit", "amount": 12.5, "transaction_date": "2026-12-26", "final_category": "Groceries"}]
    budgets = {
        "currency": "EUR", "timezone": "Europe/Berlin", "week_start": "monday",
        "weekly": {"limit_eur": 50.0, "warn_pct": 80.0, "critical_pct": 100.0},
        "monthly": {"limit_eur": 200.0, "warn_pct": 80.0, "critical_pct": 100.0},
        "categories": {},
    }

    # Winter CET (UTC+1): 2026-12-26 (Saturday) 18:30 UTC == 19:30 CET -> NOT queued!
    r_early = hub.build_and_queue_due_digests(txs, budgets, now_utc=dt.datetime(2026, 12, 26, 18, 30, tzinfo=dt.timezone.utc))
    assert r_early["newly_queued"] == [] and r_early["due_now"] == []

    # Winter CET (UTC+1): 2026-12-26 19:05 UTC == 20:05 CET -> DAILY queued!
    r_daily = hub.build_and_queue_due_digests(txs, budgets, now_utc=dt.datetime(2026, 12, 26, 19, 5, tzinfo=dt.timezone.utc))
    assert r_daily["newly_queued"] == ["daily:2026-12-26"]
    assert len(r_daily["due_now"]) == 1
    daily_id = r_daily["due_now"][0]["notif_id"]

    # Retry within same hour -> DEDUPLICATED (still only 1 row in queue, not 2!)
    r_dup = hub.build_and_queue_due_digests(txs, budgets, now_utc=dt.datetime(2026, 12, 26, 19, 30, tzinfo=dt.timezone.utc))
    assert r_dup["newly_queued"] == []
    assert len(r_dup["due_now"]) == 1

    # Deliver daily
    d_ack = hub.ack_delivery(daily_id, delivered=True)
    assert d_ack["status"] == "delivered" and d_ack["delivered_at"] is not None

    # Summer CEST (UTC+2): 2026-07-12 (Sunday) 17:10 UTC == 19:10 CEST -> WEEKLY queued!
    r_sun_wk = hub.build_and_queue_due_digests(txs, budgets, now_utc=dt.datetime(2026, 7, 12, 17, 10, tzinfo=dt.timezone.utc))
    assert "weekly:2026-W28" in r_sun_wk["newly_queued"]
    wk_id = r_sun_wk["due_now"][0]["notif_id"]
    hub.ack_delivery(wk_id, delivered=True)

    # Monday 17:10 UTC == 19:10 CEST -> NOT weekly!
    r_mon = hub.build_and_queue_due_digests(txs, budgets, now_utc=dt.datetime(2026, 7, 13, 17, 10, tzinfo=dt.timezone.utc))
    assert r_mon["newly_queued"] == []

    # Failed delivery recovery -> retry_scheduled w/ exponential backoff -> delivered on attempt 2
    enq = hub.enqueue("alert:retry-1", "test_alert", "Retry Test", "<b>Test</b>", severity="warning", financial_impact_eur=150.0)
    assert enq["deduplicated"] is False and enq["notification"]["delivery_tier"] == "immediate"
    aid = enq["notification"]["notif_id"]
    t0 = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)
    f1 = hub.ack_delivery(aid, False, "HTTP 502", now_utc=t0)
    assert f1["status"] == "retry_scheduled" and f1["attempts"] == 1
    assert hub.get_due_notifications(now_utc=t0 + dt.timedelta(seconds=60)) == []
    due_retry = hub.get_due_notifications(now_utc=t0 + dt.timedelta(seconds=301))
    assert [x["notif_id"] for x in due_retry] == [aid]
    ok = hub.ack_delivery(aid, True, now_utc=t0 + dt.timedelta(seconds=302))
    assert ok["status"] == "delivered" and ok["attempts"] == 2

    # Dead-letter after 4 failed attempts
    dl = hub.enqueue("alert:dead-1", "test_alert", "Dead Test", "<b>Dead</b>", severity="critical")
    did = dl["notification"]["notif_id"]
    for i in range(4):
        st = hub.ack_delivery(did, False, f"err-{i}", now_utc=t0 + dt.timedelta(hours=i))
    assert st["status"] == "failed_dead_letter" and st["attempts"] == 4

    # Duplicate enqueue prevented
    dup_enq = hub.enqueue("alert:dead-1", "test_alert", "Dead Test", "<b>Dead</b>", severity="critical")
    assert dup_enq["deduplicated"] is True


def test_v050_api_routes_auth_and_end_to_end(tmp_path: Path) -> None:
    """Private API endpoints require X-API-Key and integrate learning/notifications/assistant cleanly."""
    repo = InMemoryKnowledgeRepository.from_json_file(FIXTURES / "synthetic_knowledge.json")
    app = create_app(repository=repo, api_key=TEST_KEY)
    db = tmp_path / "api050.sqlite"
    le = LearningEngine(db)
    app.state.budget_store = BudgetStore(db)
    app.state.ledger_store = AppLedgerStore(db)
    app.state.learning_engine = le
    app.state.recurring_engine = RecurringEngine(db)
    app.state.notification_hub = NotificationHub(db)
    app.state.pipeline = TransactionIntelligencePipeline(repo, learning_engine=le)

    c = TestClient(app)
    assert c.get("/v1/app/notifications/history").status_code == 401
    assert c.post("/v1/app/assistant/query", json={"question": "budget"}).status_code == 401

    r_enq = c.post("/v1/app/notifications/enqueue", headers=HDR, json={
        "dedup_key": "api:test:1",
        "notif_type": "system_alert",
        "title": "API Alert",
        "body_html": "<b>API Test</b>",
        "severity": "critical",
    })
    assert r_enq.status_code == 200
    nid = r_enq.json()["notification"]["notif_id"]

    r_ack = c.post(f"/v1/app/notifications/{nid}/ack", headers=HDR, json={"delivered": True})
    assert r_ack.status_code == 200 and r_ack.json()["status"] == "delivered"

    r_hist = c.get("/v1/app/notifications/history", headers=HDR)
    assert r_hist.status_code == 200 and any(n["notif_id"] == nid for n in r_hist.json()["notifications"])

    r_due = c.post("/v1/app/notifications/due", headers=HDR, json={"transactions": [], "reference_date": "2026-12-26"})
    assert r_due.status_code == 200 and "due_now" in r_due.json()

    r_ask = c.post("/v1/app/assistant/query", headers=HDR, json={
        "question": "Am I likely to exceed my budget?",
        "transactions": [],
        "reference_date": "2026-12-26",
    })
    assert r_ask.status_code == 200 and r_ask.json()["intent"] == "budget_and_forecast"
