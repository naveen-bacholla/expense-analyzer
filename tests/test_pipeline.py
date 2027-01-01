"""Comprehensive tests for the isolated Transaction Intelligence pipeline."""
from __future__ import annotations
import json
from pathlib import Path
import pytest
from jsonschema import Draft202012Validator
from app.models.transaction import BatchAnalyzeRequest, DuplicateCandidate, TransactionRequest
from app.policies.safety import contains_unmasked_sensitive_data
from app.policies.taxonomy import (
    APPROVED_EXPENSE_CATEGORIES, ClassificationStatus, DuplicateStatus,
    EvidenceStrength, MerchantResolutionStatus, Recommendation, TransactionType,
)
from app.repositories.knowledge_repository import InMemoryKnowledgeRepository
from app.services.pipeline import TransactionIntelligencePipeline

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SCHEMAS_DIR = Path(__file__).resolve().parent.parent / "schemas"

@pytest.fixture()
def repo() -> InMemoryKnowledgeRepository:
    return InMemoryKnowledgeRepository.from_json_file(FIXTURES_DIR / "synthetic_knowledge.json")

@pytest.fixture()
def pipeline(repo: InMemoryKnowledgeRepository) -> TransactionIntelligencePipeline:
    return TransactionIntelligencePipeline(repo)

@pytest.fixture()
def response_validator() -> Draft202012Validator:
    schema = json.loads((SCHEMAS_DIR / "analysis-response.schema.json").read_text(encoding="utf-8"))
    return Draft202012Validator(schema)

@pytest.fixture()
def request_validator() -> Draft202012Validator:
    schema = json.loads((SCHEMAS_DIR / "transaction-request.schema.json").read_text(encoding="utf-8"))
    return Draft202012Validator(schema)

def test_known_merchant_card_alias_and_masking(pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import", source_record_id="t-known-1",
        payment_direction="debit", amount=24.50, currency="eur",
        booking_date="2026-12-10", counterparty_name="ABRECHNUNG KARTE",
        description="Fresh Mart City//BERLIN/DE 09-12-2026T14:22:10 Kartennr. 4532 1111 2222 3333",
        payment_method="card",
    )
    res = pipeline.analyze_one(req)
    assert res.merchant.status == MerchantResolutionStatus.RESOLVED_ALIAS
    assert res.merchant.display_name == "FreshMart"
    assert res.transaction_type.transaction_type == TransactionType.EXPENSE
    assert res.classification.status == ClassificationStatus.CLASSIFIED
    assert res.classification.category == "Groceries"
    assert res.normalized.transaction_date == "2026-12-09"
    assert res.normalized.transaction_time == "14:22:10"
    assert res.confidence.confidence_score is None
    assert res.confidence.is_calibrated is False
    assert res.confidence.evidence_strength == EvidenceStrength.STRONG
    assert res.recommendation == Recommendation.ACCEPT_SUGGESTION
    assert not contains_unmasked_sensitive_data(res.model_dump_json())

def test_payone_processor_extracts_merchant_separately(pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import", source_record_id="t-payone-1",
        payment_direction="debit", amount=18.20, currency="EUR",
        booking_date="2026-12-11", counterparty_name="PAYONE GmbH",
        description="FreshMart dankt fuer deinen Einkauf Bluecode ID TEST12 10.12.2026 16 40 POS 1001",
        payment_method="direct_debit",
    )
    res = pipeline.analyze_one(req)
    assert res.processor.detected is True
    assert res.processor.processor_name == "PAYONE GmbH"
    assert res.merchant.status == MerchantResolutionStatus.RESOLVED_VIA_PROCESSOR
    assert res.merchant.display_name == "FreshMart"
    assert res.classification.category == "Groceries"
    assert res.normalized.transaction_date == "2026-12-10"
    assert res.normalized.transaction_time == "16:40:00"
    assert res.recommendation == Recommendation.ACCEPT_SUGGESTION

def test_payone_without_merchant_never_becomes_merchant(pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import", source_record_id="t-payone-empty",
        payment_direction="debit", amount=12.00, currency="EUR",
        transaction_date="2026-12-11", counterparty_name="PAYONE GmbH",
        description="Settlement ref ABC-9988", payment_method="direct_debit",
    )
    res = pipeline.analyze_one(req)
    assert res.processor.detected is True
    assert res.processor.processor_name == "PAYONE GmbH"
    assert res.merchant.status == MerchantResolutionStatus.UNRESOLVED
    assert res.merchant.display_name is None
    assert res.classification.category is None
    assert res.recommendation == Recommendation.REQUEST_CLARIFICATION

def test_paypal_and_collection_agency_resolution(pipeline: TransactionIntelligencePipeline) -> None:
    p_req = TransactionRequest(
        source_channel="csv_import", source_record_id="t-paypal-1",
        payment_direction="debit", amount=3.40, currency="EUR",
        transaction_date="2026-12-12", counterparty_name="ABRECHNUNG KARTE",
        description="PAYPAL .SCOOTYGO//10000000001/DE 12-12-2026T08:15:00",
        payment_method="card",
    )
    p_res = pipeline.analyze_one(p_req)
    assert p_res.processor.processor_name == "PayPal"
    assert p_res.merchant.display_name == "ScootyGo Mobility"
    assert p_res.merchant.status == MerchantResolutionStatus.RESOLVED_VIA_PROCESSOR
    assert p_res.classification.category == "Transport"

    c_req = TransactionRequest(
        source_channel="csv_import", source_record_id="t-coll-1",
        payment_direction="debit", amount=39.99, currency="EUR",
        transaction_date="2026-12-01", counterparty_name="Finion Capital GmbH",
        description="Einzug fuer FitClub Sample/Monthly fee",
        payment_method="direct_debit",
    )
    c_res = pipeline.analyze_one(c_req)
    assert c_res.processor.processor_name == "Finion Capital GmbH"
    assert c_res.processor.is_collection_agency is True
    assert c_res.merchant.display_name == "FitClub Sample"
    assert c_res.classification.category == "Health"

def test_remittance_service_is_third_party_transfer(pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import", source_record_id="t-remit-1",
        payment_direction="debit", amount=250.00, currency="EUR",
        transaction_date="2026-12-02", counterparty_name="ABRECHNUNG KARTE",
        description="RemitFlow//Dublin/IE 02-12-2026T10:00:00",
        payment_method="card",
    )
    res = pipeline.analyze_one(req)
    assert res.processor.is_remittance_service is True
    assert res.transaction_type.transaction_type == TransactionType.THIRD_PARTY_TRANSFER
    assert res.classification.status == ClassificationStatus.NOT_APPLICABLE
    assert res.classification.category is None
    assert res.recommendation == Recommendation.EXCLUDE_NON_EXPENSE

def test_income_vs_unknown_credit_never_defaults(pipeline: TransactionIntelligencePipeline) -> None:
    sal = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-sal-1",
        payment_direction="credit", amount=2500.00, currency="EUR",
        booking_date="2026-12-01", counterparty_name="Example Employer GmbH",
        description="Gehalt Dezember 2026", payment_method="sepa_transfer",
    ))
    assert sal.transaction_type.transaction_type == TransactionType.INCOME
    assert sal.classification.category is None
    assert sal.recommendation == Recommendation.EXCLUDE_NON_EXPENSE

    unk = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-unk-credit",
        payment_direction="credit", amount=120.00, currency="EUR",
        booking_date="2026-12-05", counterparty_name="Sample Person",
        description="Gutschrift", payment_method="sepa_transfer",
    ))
    assert unk.transaction_type.transaction_type == TransactionType.UNKNOWN
    assert unk.classification.category is None
    assert unk.confidence.evidence_strength == EvidenceStrength.NONE
    assert unk.recommendation == Recommendation.REQUEST_CLARIFICATION

def test_refund_and_reversal_not_ordinary_expense(pipeline: TransactionIntelligencePipeline) -> None:
    ref = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-ref-1",
        payment_direction="credit", amount=49.90, currency="EUR",
        booking_date="2026-12-06", counterparty_name="NordGrocer",
        description="Erstattung Retoure", payment_method="card",
    ))
    assert ref.transaction_type.transaction_type == TransactionType.REFUND
    assert ref.classification.status == ClassificationStatus.NOT_APPLICABLE
    assert ref.classification.category is None
    assert ref.recommendation == Recommendation.EXCLUDE_NON_EXPENSE

    rev = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-rev-1",
        payment_direction="credit", amount=15.00, currency="EUR",
        booking_date="2026-12-06", counterparty_name="NordGrocer",
        description="Stornierung Kartenzahlung", payment_method="card",
    ))
    assert rev.transaction_type.transaction_type == TransactionType.REVERSAL
    assert rev.classification.status == ClassificationStatus.NOT_APPLICABLE
    assert rev.recommendation == Recommendation.EXCLUDE_NON_EXPENSE

def test_own_and_third_party_transfers(pipeline: TransactionIntelligencePipeline) -> None:
    own = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-own-1",
        payment_direction="debit", amount=300.00, currency="EUR",
        booking_date="2026-12-07", counterparty_name="Demo Owner",
        description="Own Savings Account Transfer", payment_method="sepa_transfer",
    ))
    assert own.transaction_type.transaction_type == TransactionType.OWN_TRANSFER
    assert own.classification.category is None
    assert own.recommendation == Recommendation.EXCLUDE_NON_EXPENSE

    p2p = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-p2p-1",
        payment_direction="debit", amount=75.00, currency="EUR",
        booking_date="2026-12-08", counterparty_name="Alex Example",
        description="Shared dinner split", payment_method="sepa_transfer",
    ))
    assert p2p.transaction_type.transaction_type == TransactionType.THIRD_PARTY_TRANSFER
    assert p2p.classification.category is None
    assert p2p.recommendation == Recommendation.EXCLUDE_NON_EXPENSE

def test_bank_fee_and_cash_withdrawal(pipeline: TransactionIntelligencePipeline) -> None:
    fee = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-fee-1",
        payment_direction="debit", amount=9.90, currency="EUR",
        booking_date="2026-12-09", counterparty_name=None,
        description="Kontoabschluss Q4 Kontoführung", payment_method="unknown",
    ))
    assert fee.transaction_type.transaction_type == TransactionType.BANK_FEE
    assert fee.classification.category == "Fees & Taxes"
    assert fee.merchant.status == MerchantResolutionStatus.NOT_APPLICABLE
    assert fee.recommendation == Recommendation.ACCEPT_SUGGESTION

    atm = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-atm-1",
        payment_direction="debit", amount=100.00, currency="EUR",
        booking_date="2026-12-09", counterparty_name="ABRECHNUNG KARTE",
        description="Geldautomat Hauptbahnhof", payment_method="atm_cash",
    ))
    assert atm.transaction_type.transaction_type == TransactionType.CASH_WITHDRAWAL
    assert atm.classification.status == ClassificationStatus.NOT_APPLICABLE
    assert atm.recommendation == Recommendation.REQUEST_CLARIFICATION

def test_unknown_merchant_and_unverified_ai_suggestion_ignored(pipeline: TransactionIntelligencePipeline) -> None:
    res = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-unv-1",
        payment_direction="debit", amount=29.00, currency="EUR",
        booking_date="2026-12-12", counterparty_name="MysteryShop GmbH",
        description="MysteryShop Order 42", payment_method="card",
    ))
    assert res.merchant.status == MerchantResolutionStatus.UNRESOLVED
    assert res.merchant.display_name is None
    assert res.classification.category is None
    assert res.recommendation == Recommendation.REQUEST_CLARIFICATION
    assert len(res.unverified_suggestions) == 1
    assert res.unverified_suggestions[0].used_for_decision is False
    assert res.confidence.evidence_strength == EvidenceStrength.WEAK

def test_unverified_alias_not_used(pipeline: TransactionIntelligencePipeline) -> None:
    res = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-unv-alias",
        payment_direction="debit", amount=14.00, currency="EUR",
        booking_date="2026-12-12", counterparty_name="UnverifiedShop",
        description="UnverifiedShop order", payment_method="card",
    ))
    assert res.merchant.status == MerchantResolutionStatus.UNRESOLVED
    assert res.classification.category is None

def test_ambiguous_merchant_abstains(pipeline: TransactionIntelligencePipeline) -> None:
    res = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-amb-1",
        payment_direction="debit", amount=19.99, currency="EUR",
        booking_date="2026-12-12", counterparty_name="SharedBrand Outlet",
        description="SharedBrand purchase", payment_method="card",
    ))
    assert res.merchant.status == MerchantResolutionStatus.AMBIGUOUS
    assert res.classification.status == ClassificationStatus.ABSTAINED
    assert res.classification.category is None
    assert res.recommendation == Recommendation.ABSTAIN

def test_unsupported_category_rejected(pipeline: TransactionIntelligencePipeline) -> None:
    res = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-badcat-1",
        payment_direction="debit", amount=99.00, currency="EUR",
        booking_date="2026-12-12", counterparty_name="BadCat Store",
        description="BadCat purchase", payment_method="card",
    ))
    assert res.classification.category is None
    assert res.classification.rejected_candidate_category == "InventedLuxuryCategory"
    assert any("UNSUPPORTED_CATEGORY_REJECTED" in w for w in res.warnings)
    assert res.recommendation == Recommendation.MANUAL_REVIEW

def test_conflicting_transaction_type_signals(pipeline: TransactionIntelligencePipeline) -> None:
    res = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="t-conflict-1",
        payment_direction="credit", amount=40.00, currency="EUR",
        booking_date="2026-12-12", counterparty_name="NordGrocer",
        description="Refund and Stornierung chargeback", payment_method="card",
    ))
    assert res.transaction_type.transaction_type == TransactionType.UNKNOWN
    assert len(res.transaction_type.conflicting_signals) >= 2
    assert res.recommendation == Recommendation.MANUAL_REVIEW

def test_duplicate_detection_exact_cross_source_and_insufficient(pipeline: TransactionIntelligencePipeline) -> None:
    # Exact duplicate by source_record_id
    d_exact = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="dup-1",
        payment_direction="debit", amount=10.00, currency="EUR", transaction_date="2026-12-10",
        counterparty_name="FreshMart", candidate_transactions=[DuplicateCandidate(source_record_id="dup-1", source_channel="csv_import")],
    ))
    assert d_exact.duplicate.status == DuplicateStatus.EXACT_DUPLICATE
    assert d_exact.recommendation == Recommendation.FLAG_DUPLICATE_REVIEW

    # Cross-source Gmail (no merchant) vs CSV (FreshMart) within 3 days
    d_cross = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="csv-cross-1",
        payment_direction="debit", amount=24.50, currency="EUR", transaction_date="2026-12-09",
        counterparty_name="FreshMart",
        candidate_transactions=[DuplicateCandidate(
            source_record_id="gmail:alert-1", source_channel="gmail",
            payment_direction="debit", amount=24.50, currency="EUR", transaction_date="2026-12-10",
        )],
    ))
    assert d_cross.duplicate.status == DuplicateStatus.POSSIBLE_CROSS_SOURCE_DUPLICATE
    assert d_cross.recommendation == Recommendation.FLAG_DUPLICATE_REVIEW

    # Insufficient evidence (missing date on incoming transaction)
    d_ins = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="no-date-1",
        payment_direction="debit", amount=10.00, currency="EUR",
        counterparty_name="FreshMart",
    ))
    assert d_ins.duplicate.status == DuplicateStatus.INSUFFICIENT_EVIDENCE
    assert any("MISSING_DATE" in w for w in d_ins.warnings)

    # Same-day, same-amount with DISTINCT transaction_time stays UNIQUE
    d_distinct = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="same-amt-2",
        payment_direction="debit", amount=5.00, currency="EUR",
        transaction_date="2026-12-10", transaction_time="15:00:00",
        counterparty_name="FreshMart",
        candidate_transactions=[DuplicateCandidate(
            source_record_id="same-amt-1", source_channel="csv_import",
            payment_direction="debit", amount=5.00, currency="EUR",
            transaction_date="2026-12-10", transaction_time="09:00:00",
            counterparty_name="FreshMart",
        )],
    ))
    assert d_distinct.duplicate.status == DuplicateStatus.UNIQUE

def test_malformed_dates_masked_refs_and_never_invents_time(pipeline: TransactionIntelligencePipeline) -> None:
    res = pipeline.analyze_one(TransactionRequest(
        source_channel="gmail", source_record_id="malformed-1",
        payment_direction="debit", amount=15.00, currency="EUR",
        transaction_date="2026-02-30", booking_date="2026-12-14",
        counterparty_name="Unknown Shop",
        description="IBAN DE89370400440532013000 KREF:SECRET999123",
        payment_method="card",
    ))
    assert res.normalized.transaction_date is None
    assert res.normalized.transaction_time is None
    assert res.normalized.effective_date == "2026-12-14"
    assert res.normalized.date_source == "booking_date_fallback"
    assert any("MALFORMED_DATE" in w for w in res.warnings)
    dumped = res.model_dump_json()
    assert "DE89370400440532013000" not in dumped
    assert "SECRET999123" not in dumped

def test_deterministic_and_schema_valid_all_fixtures(
    pipeline: TransactionIntelligencePipeline,
    request_validator: Draft202012Validator,
    response_validator: Draft202012Validator,
) -> None:
    items = json.loads((FIXTURES_DIR / "synthetic_transactions.json").read_text(encoding="utf-8"))
    for raw in items:
        request_validator.validate(raw)
        req = TransactionRequest.model_validate(raw)
        r1 = pipeline.analyze_one(req).model_dump(mode="json")
        r2 = pipeline.analyze_one(req).model_dump(mode="json")
        assert r1 == r2
        response_validator.validate(r1)
        assert r1["confidence"]["confidence_score"] is None
        assert r1["governance"] == {
            "writes_to_ledger": False,
            "sends_telegram": False,
            "auto_promotes_knowledge": False,
            "uses_external_ai": False,
            "final_decision_authority": "n8n",
        }
        assert r1["classification"]["category"] in (*APPROVED_EXPENSE_CATEGORIES, None)
        assert not contains_unmasked_sensitive_data(json.dumps(r1))

def test_batch_processing_and_intra_batch_duplicates(pipeline: TransactionIntelligencePipeline) -> None:
    items = json.loads((FIXTURES_DIR / "synthetic_transactions.json").read_text(encoding="utf-8"))
    batch = BatchAnalyzeRequest(transactions=[TransactionRequest.model_validate(x) for x in items])
    out = pipeline.analyze_batch(batch)
    assert out.total_received == len(items)
    assert out.total_analyzed == len(items)
    assert sum(out.summary_by_recommendation.values()) == len(items)
    assert out.summary_by_duplicate_status.get("possible_cross_source_duplicate", 0) >= 1
