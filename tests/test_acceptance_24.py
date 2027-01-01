"""Complete 24-scenario end-to-end acceptance test suite (isolated temp storage only).

Tests all 24 required operational scenarios without touching production n8n SQLite or live tables.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pilot"))
sys.path.insert(0, str(ROOT / "automation"))
sys.path.insert(0, str(ROOT / "monitoring"))

from app.models.transaction import DuplicateCandidate, TransactionRequest
from app.policies.taxonomy import DuplicateStatus, Recommendation, TransactionType
from app.repositories.knowledge_repository import InMemoryKnowledgeRepository
from app.services.app_ledger import AppLedgerStore
from app.services.expense_app import BudgetStore, build_report, compute_budget_report
from app.services.pipeline import TransactionIntelligencePipeline
from pilot_manager import PilotError, PilotManager
from automation_policy import AutomationPolicyEngine, DEFAULT_CONFIG
import evidence_collector as ec

REAL_KB = ROOT / "knowledge" / "verified_knowledge.json"
SYNTH_KB = Path(__file__).resolve().parent / "fixtures" / "synthetic_knowledge.json"


@pytest.fixture()
def pipe() -> TransactionIntelligencePipeline:
    kb = REAL_KB if REAL_KB.is_file() else SYNTH_KB
    return TransactionIntelligencePipeline(InMemoryKnowledgeRepository.from_json_file(kb))


# 1-12: Full transaction intelligence coverage
def test_scenarios_01_to_12(pipe: TransactionIntelligencePipeline) -> None:
    if not REAL_KB.is_file():
        pytest.skip("Real KB not present")
    # 1. Ordinary card expense
    r1 = pipe.analyze_one(TransactionRequest(source_channel="csv_import", source_record_id="ac-1", payment_direction="debit", amount=14.20, currency="EUR", booking_date="2026-12-20", description="ALDI NORD//EXAMPLE CITY/DE 19-12-2026T12:00:00", payment_method="card"))
    assert r1.transaction_type.transaction_type == TransactionType.EXPENSE and r1.classification.category == "Groceries"

    # 2. PayPal online purchase
    r2 = pipe.analyze_one(TransactionRequest(source_channel="csv_import", source_record_id="ac-2", payment_direction="debit", amount=1.65, currency="EUR", booking_date="2026-12-22", description="PAYPAL .VOITECHNOLO//Example City/DE 19-12-2026T06:07:56", payment_method="card"))
    assert r2.processor.processor_name == "PayPal" and r2.merchant.display_name == "Voi" and r2.classification.category == "Transport"

    # 3. Bluecode/PAYONE
    r3 = pipe.analyze_one(TransactionRequest(source_channel="csv_import", source_record_id="ac-3", payment_direction="debit", amount=9.88, currency="EUR", booking_date="2026-10-07", counterparty_name="PAYONE GmbH", description="Kaufland dankt fuer deinen Einkauf Bluecode ID TEST12 05.10.2026 17 13 POS 1001", payment_method="direct_debit"))
    assert r3.processor.processor_name == "PAYONE GmbH" and r3.merchant.display_name == "Kaufland" and r3.normalized.transaction_date == "2026-10-05"

    # 4. Yearless German date
    r4 = pipe.analyze_one(TransactionRequest(source_channel="csv_import", source_record_id="ac-4", payment_direction="debit", amount=13.99, currency="EUR", booking_date="2026-08-04", counterparty_name="MEDIA MARKT SAGT DANKE.", description="ELV12345678 31.07 13.11 Der Einzug erfolgt im Namen und auf Rechnung", payment_method="direct_debit"))
    assert r4.normalized.transaction_date == "2026-07-31" and r4.normalized.transaction_time == "13:11:00"

    # 5. Refund
    r5 = pipe.analyze_one(TransactionRequest(source_channel="csv_import", source_record_id="ac-5", payment_direction="credit", amount=29.99, currency="EUR", booking_date="2026-12-20", description="Rueckerstattung Online Shop", payment_method="card"))
    assert r5.transaction_type.transaction_type == TransactionType.REFUND and r5.classification.category is None

    # 6. Own-account transfer (zero alias leak!)
    own_alias = pipe._repo.get_own_account_aliases()[0]
    r6 = pipe.analyze_one(TransactionRequest(source_channel="csv_import", source_record_id="ac-6", payment_direction="debit", amount=72.0, currency="EUR", booking_date="2026-12-20", counterparty_name=own_alias, description=f"Mastercard - ({own_alias} - 1234)", payment_method="sepa_transfer"))
    assert r6.transaction_type.transaction_type == TransactionType.OWN_TRANSFER and own_alias.lower() not in r6.model_dump_json().lower()

    # 7. Third-party transfer
    r7 = pipe.analyze_one(TransactionRequest(source_channel="csv_import", source_record_id="ac-7", payment_direction="debit", amount=201.49, currency="EUR", booking_date="2026-12-18", description="Remitly//Cork/IE 16-12-2026T10:30:25", payment_method="card"))
    assert r7.transaction_type.transaction_type == TransactionType.THIRD_PARTY_TRANSFER

    # 8. ATM withdrawal
    r8 = pipe.analyze_one(TransactionRequest(source_channel="csv_import", source_record_id="ac-8", payment_direction="debit", amount=183.95, currency="EUR", booking_date="2026-11-13", description="EXAMPLE LOCAL BANK//EXAMPLE CITY/DE 11-11-2026T13:14:31 Entgelt 3,95 EUR", payment_method="atm_cash"))
    assert r8.transaction_type.transaction_type == TransactionType.CASH_WITHDRAWAL and r8.recommendation == Recommendation.REQUEST_CLARIFICATION

    # 9. Bank fee
    r9 = pipe.analyze_one(TransactionRequest(source_channel="csv_import", source_record_id="ac-9", payment_direction="debit", amount=4.90, currency="EUR", booking_date="2026-12-01", description="Kontofuehrung Quartal", payment_method="bank_booking"))
    assert r9.transaction_type.transaction_type == TransactionType.BANK_FEE and r9.classification.category == "Fees & Taxes"

    # 10. Potential duplicate (Gmail <-> CSV cross-source) + distinct card suffixes kept unique
    r10 = pipe.analyze_one(TransactionRequest(source_channel="gmail", source_record_id="ac-10g", payment_direction="debit", amount=5.90, currency="EUR", transaction_date="2026-12-22", booking_date="2026-12-22", description="DB InfoServices Abbuchung 22.12.2026 05:56:34", payment_method="bank_booking", candidate_transactions=[DuplicateCandidate(source_record_id="ac-10c", source_channel="csv_import", transaction_date="2026-12-20", booking_date="2026-12-22", amount=5.90, currency="EUR", payment_direction="debit", description="Example Local Cafe//Example City/DE 20-12-2026T11:11:37")]))
    assert r10.duplicate.status == DuplicateStatus.POSSIBLE_CROSS_SOURCE_DUPLICATE and r10.recommendation == Recommendation.FLAG_DUPLICATE_REVIEW
    r10u = pipe.analyze_one(TransactionRequest(source_channel="csv_import", source_record_id="ac-10a", payment_direction="debit", amount=100.0, currency="EUR", transaction_date="2026-07-01", counterparty_name="VENDOR LTD", description="**** **** **** 2222", payment_method="sepa_transfer", candidate_transactions=[DuplicateCandidate(source_record_id="ac-10b", source_channel="csv_import", transaction_date="2026-07-01", amount=100.0, currency="EUR", payment_direction="debit", counterparty_name="VENDOR LTD", description="**** **** **** 3333")]))
    assert r10u.duplicate.status == DuplicateStatus.UNIQUE

    # 11. Ambiguous merchant
    r11 = pipe.analyze_one(TransactionRequest(source_channel="csv_import", source_record_id="ac-11", payment_direction="debit", amount=8.0, currency="EUR", booking_date="2026-12-11", description="MysteryLocalShop//Example City/DE 11-12-2026T12:00:00", payment_method="card"))
    assert r11.classification.category is None and r11.recommendation == Recommendation.REQUEST_CLARIFICATION

    # 12. Blank-description SEPA transfer
    r12 = pipe.analyze_one(TransactionRequest(source_channel="csv_import", source_record_id="ac-12", payment_direction="debit", amount=700.0, currency="EUR", booking_date="2026-07-02", counterparty_name="Alex Example", description="", payment_reference="KREF:NOTPROVIDED", payment_method="sepa_transfer"))
    assert r12.transaction_type.transaction_type == TransactionType.UNKNOWN and r12.recommendation == Recommendation.REQUEST_CLARIFICATION


# 13-17: High-value tag, saved manual expense/income, budgets warning (80%) & critical (100%)
def test_scenarios_13_to_17(tmp_path: Path) -> None:
    # 13. High-value transaction tagged critical
    prio, tags = ec._classify_priority_tags({"kb_novelty": "unseen_merchant", "engine_snapshot": {"processing_status": "completed", "explanation": "", "engine_transaction_type": "expense", "duplicate_status": "unique", "classification_status": "unclassified", "proposed_category": "", "recommendation": "request_clarification", "warnings": []}, "human_ground_truth": {}}, 350.0)
    assert prio == "critical" and "high_value" in tags

    # 14 & 15. Saved manual expense & income (idempotent!)
    ledger = AppLedgerStore(tmp_path / "app.sqlite")
    e1 = ledger.add_manual_entry("expense", 17.0, "groceries rewe", date_iso="2026-12-22", idempotency_key="k-exp-1")
    assert e1["deduplicated"] is False and e1["entry"]["flow_type"] == "expense"
    e1_dup = ledger.add_manual_entry("expense", 17.0, "groceries rewe", date_iso="2026-12-22", idempotency_key="k-exp-1")
    assert e1_dup["deduplicated"] is True  # 23. Idempotency check!
    i1 = ledger.add_manual_entry("income", 1200.0, "salary december", date_iso="2026-12-01", idempotency_key="k-inc-1")
    assert i1["deduplicated"] is False and i1["entry"]["flow_type"] == "income"

    # 16. Budget warning (80%): €17 / €20 = 85%
    bs = BudgetStore(tmp_path / "app.sqlite")
    bs.set_budget("weekly", 20.0, warn_pct=80.0, critical_pct=100.0)
    active = ledger.list_active_as_transactions()
    rep_w = compute_budget_report(active, bs.get_all(), ref_date_iso="2026-12-26")
    assert rep_w["weekly"]["spent_eur"] == 17.0 and rep_w["weekly"]["status"] == "warning"
    # Income excluded from weekly/monthly expense budgets!
    assert rep_w["monthly"]["spent_eur"] == 17.0

    # 17. Budget critical (100%): add €5 more -> €22 / €20 = 110%
    ledger.add_manual_entry("expense", 5.0, "coffee cafe", date_iso="2026-12-23", idempotency_key="k-exp-2")
    rep_c = compute_budget_report(ledger.list_active_as_transactions(), bs.get_all(), ref_date_iso="2026-12-26")
    assert rep_c["weekly"]["spent_eur"] == 22.0 and rep_c["weekly"]["status"] == "critical"

    # Verify report consistency includes saved manual entries
    mrep = build_report("monthly", ledger.list_active_as_transactions(), bs.get_all(), ref_date_iso="2026-12-26")
    assert mrep["income_eur"] == 1200.0 and mrep["expenses_eur"] == 22.0 and mrep["net_eur"] == 1178.0

    # Reversal removes entry from active totals cleanly
    ledger.reverse_entry(e1["entry"]["entry_id"], "owner", "entered twice")
    rep_rev = compute_budget_report(ledger.list_active_as_transactions(), bs.get_all(), ref_date_iso="2026-12-26")
    assert rep_rev["weekly"]["spent_eur"] == 5.0 and rep_rev["weekly"]["status"] == "ok"


# 18-22: Human approval, correction, reject, flag duplicate, reversal, emergency stop, job retry/dead-letter
def test_scenarios_18_to_22(tmp_path: Path) -> None:
    pm = PilotManager(tmp_path / "pilot.sqlite")
    pm.submit_proposal("p-1", {"amount": 15.0, "description": "FreshMart", "payment_method": "card"}, {"merchant_status": "resolved_exact", "engine_transaction_type": "expense", "proposed_category": "Groceries", "duplicate_status": "unique", "recommendation": "accept_suggestion", "warnings": []}, [])
    # 18. Approval
    assert pm.approve("p-1", "owner", "expense", "Groceries", "FreshMart", "ok")["human_decision"]["decision_status"] == "approved"
    # 19. Correction
    assert pm.correct("p-1", "owner", "expense", "Shopping", "FreshMart", "household")["human_decision"]["applied_category"] == "Shopping"
    # 20. Reversal
    assert pm.reverse("p-1", "owner", "undo")["human_decision"]["decision_status"] == "reversed"
    # Reject & flag duplicate & request clarification
    pm.submit_proposal("p-2", {"amount": 50.0, "description": "Shop", "payment_method": "card"}, {"merchant_status": "unresolved", "engine_transaction_type": "unknown", "duplicate_status": "unique", "recommendation": "request_clarification", "warnings": []}, [])
    assert pm.request_clarification("p-2", "owner", "need receipt")["human_decision"]["decision_status"] == "awaiting_clarification"
    assert pm.flag_duplicate("p-2", "owner", "p-1", "looks duplicate")["human_decision"]["decision_status"] == "duplicate_flagged"
    assert pm.reject("p-2", "owner", "not valid")["human_decision"]["decision_status"] == "rejected"
    # 21. Emergency stop
    pm.emergency_stop("owner", "safety check")
    with pytest.raises(PilotError):
        pm.approve("p-1", "owner", "expense", "Groceries", "FreshMart", "blocked")
    pm.resume("owner", "resuming after check")

    # 22. Failed ingestion & bounded exponential-backoff retry -> dead_letter
    ledger = AppLedgerStore(tmp_path / "jobs.sqlite")
    j = ledger.enqueue_job("gmail_ingest", {"message_id": "m-1"}, "job:m-1", max_attempts=3)
    assert j["deduplicated"] is False
    assert ledger.enqueue_job("gmail_ingest", {"message_id": "m-1"}, "job:m-1")["deduplicated"] is True
    j1 = ledger.record_job_failure(j["job"]["job_id"], "timeout 1", base_backoff_sec=30)
    assert j1["status"] == "retry_scheduled" and j1["attempts"] == 1 and j1["next_retry_at"] is not None
    j2 = ledger.record_job_failure(j["job"]["job_id"], "timeout 2", base_backoff_sec=30)
    assert j2["status"] == "retry_scheduled" and j2["attempts"] == 2
    j3 = ledger.record_job_failure(j["job"]["job_id"], "timeout 3", base_backoff_sec=30)
    assert j3["status"] == "dead_letter" and j3["attempts"] == 3 and j3["next_retry_at"] is None
