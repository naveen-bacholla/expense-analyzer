"""Phase E-G regression tests for the four defects, knowledge loading, and taxonomy."""
from __future__ import annotations
import json
from pathlib import Path
import pytest
from app.main import create_app
from app.models.transaction import DuplicateCandidate, TransactionRequest
from app.policies.taxonomy import (
    APPROVED_CATEGORY_SET,
    ClassificationStatus,
    DuplicateStatus,
    EvidenceStrength,
    MerchantResolutionStatus,
    Recommendation,
    TransactionType,
)
from app.repositories.knowledge_repository import InMemoryKnowledgeRepository
from app.services.pipeline import TransactionIntelligencePipeline

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
REAL_KNOWLEDGE_PATH = Path(__file__).resolve().parent.parent / "knowledge" / "verified_knowledge.json"


@pytest.fixture()
def synth_pipeline() -> TransactionIntelligencePipeline:
    repo = InMemoryKnowledgeRepository.from_json_file(FIXTURES_DIR / "synthetic_knowledge.json")
    return TransactionIntelligencePipeline(repo)


# Defect 1: ATM withdrawals without atm/geldautomat keyword in description
def test_atm_withdrawal_by_payment_method_without_keyword(synth_pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import",
        source_record_id="reg-atm-27",
        payment_direction="debit",
        amount=183.95,
        currency="EUR",
        transaction_date="2026-11-11",
        booking_date="2026-11-13",
        counterparty_name="ABRECHNUNG KARTE",
        description="EXAMPLE LOCAL BANK//EXAMPLE CITY/DE 11-11-2026T13:14:31 Kartennr. **** **** **** 1111 Entgelt 3,95 EUR",
        payment_method="atm_cash",
    )
    res = synth_pipeline.analyze_one(req)
    assert res.transaction_type.transaction_type == TransactionType.CASH_WITHDRAWAL
    assert res.transaction_type.rule_id == "payment-method-atm-cash"
    assert res.classification.category is None
    assert res.recommendation == Recommendation.REQUEST_CLARIFICATION
    assert res.confidence.evidence_strength == EvidenceStrength.MODERATE


def test_atm_reversal_still_classified_as_reversal(synth_pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import",
        source_record_id="reg-atm-rev",
        payment_direction="credit",
        amount=100.00,
        currency="EUR",
        transaction_date="2026-11-12",
        counterparty_name="Example Local Bank",
        description="Storno Barauszahlung",
        payment_method="atm_cash",
    )
    res = synth_pipeline.analyze_one(req)
    assert res.transaction_type.transaction_type == TransactionType.REVERSAL
    assert res.recommendation == Recommendation.EXCLUDE_NON_EXPENSE


# Defect 2: False-positive exact duplicates when masked card suffixes or references differ
def test_same_day_same_amount_distinct_card_suffix_is_unique(synth_pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import",
        source_record_id="reg-dup-196",
        payment_direction="debit",
        amount=100.00,
        currency="EUR",
        transaction_date="2026-07-01",
        booking_date="2026-07-01",
        counterparty_name="EXAMPLE SERVICES LTD",
        description="**** **** **** 2222",
        payment_reference="KREF:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1",
        payment_method="sepa_transfer",
        candidate_transactions=[
            DuplicateCandidate(
                source_record_id="reg-dup-197",
                source_channel="csv_import",
                transaction_date="2026-07-01",
                booking_date="2026-07-01",
                amount=100.00,
                currency="EUR",
                payment_direction="debit",
                counterparty_name="EXAMPLE SERVICES LTD",
                description="**** **** **** 3333",
                payment_reference="KREF:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa2",
            )
        ],
    )
    res = synth_pipeline.analyze_one(req)
    assert res.duplicate.status == DuplicateStatus.UNIQUE
    assert res.duplicate.matches == []


def test_same_day_same_amount_distinct_real_refs_is_unique(synth_pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import",
        source_record_id="reg-dup-ref-1",
        payment_direction="debit",
        amount=50.00,
        currency="EUR",
        transaction_date="2026-07-02",
        counterparty_name="Vendor GmbH",
        description="Invoice payment",
        payment_reference="INV-2026-001",
        payment_method="sepa_transfer",
        candidate_transactions=[
            DuplicateCandidate(
                source_record_id="reg-dup-ref-2",
                source_channel="csv_import",
                transaction_date="2026-07-02",
                amount=50.00,
                currency="EUR",
                payment_direction="debit",
                counterparty_name="Vendor GmbH",
                description="Invoice payment",
                payment_reference="INV-2026-002",
            )
        ],
    )
    res = synth_pipeline.analyze_one(req)
    assert res.duplicate.status == DuplicateStatus.UNIQUE


def test_true_same_channel_identical_tx_still_exact_duplicate(synth_pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import",
        source_record_id="reg-dup-exact-1",
        payment_direction="debit",
        amount=100.00,
        currency="EUR",
        transaction_date="2026-07-01",
        counterparty_name="EXAMPLE SERVICES LTD",
        description="**** **** **** 2222",
        payment_reference="KREF:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1",
        payment_method="sepa_transfer",
        candidate_transactions=[
            DuplicateCandidate(
                source_record_id="reg-dup-exact-2",
                source_channel="csv_import",
                transaction_date="2026-07-01",
                amount=100.00,
                currency="EUR",
                payment_direction="debit",
                counterparty_name="EXAMPLE SERVICES LTD",
                description="**** **** **** 2222",
                payment_reference="KREF:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1",
            )
        ],
    )
    res = synth_pipeline.analyze_one(req)
    assert res.duplicate.status == DuplicateStatus.EXACT_DUPLICATE
    assert res.recommendation == Recommendation.FLAG_DUPLICATE_REVIEW


# Defect 3: Own-account transfer detection with alias (and no false positive on card purchases)
def test_own_account_mastercard_transfer_detected(synth_pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import",
        source_record_id="reg-own-50",
        payment_direction="debit",
        amount=72.00,
        currency="EUR",
        transaction_date="2026-10-19",
        booking_date="2026-10-19",
        counterparty_name="Demo Owner",
        description="Mastercard - (Demo Owner - 1234)",
        payment_reference="KREF:NOTPROVIDED",
        payment_method="sepa_transfer",
    )
    res = synth_pipeline.analyze_one(req)
    assert res.transaction_type.transaction_type == TransactionType.OWN_TRANSFER
    assert res.classification.category is None
    assert res.recommendation == Recommendation.EXCLUDE_NON_EXPENSE


def test_card_purchase_with_owner_counterparty_not_own_transfer(synth_pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import",
        source_record_id="reg-card-owner",
        payment_direction="debit",
        amount=19.99,
        currency="EUR",
        transaction_date="2026-10-20",
        counterparty_name="Demo Owner",
        description="FreshMart City//BERLIN/DE 20-10-2026T12:00:00",
        payment_method="card",
    )
    res = synth_pipeline.analyze_one(req)
    assert res.transaction_type.transaction_type == TransactionType.EXPENSE
    assert res.classification.category == "Groceries"


# Defect 4: Rent detection including "Rent - july" and full/short DE/EN month names
@pytest.mark.parametrize(
    "desc",
    [
        "Rent - july",
        "rent - december",
        "rent (dec)",
        "Rent / August",
        "room rent",
        "room rent + water bill (DEC)",
        "Miete Dezember",
        "Kaltmiete Oktober",
    ],
)
def test_rent_descriptions_not_excluded_as_p2p(synth_pipeline: TransactionIntelligencePipeline, desc: str) -> None:
    req = TransactionRequest(
        source_channel="csv_import",
        source_record_id=f"reg-rent-{desc[:10]}",
        payment_direction="debit",
        amount=165.00,
        currency="EUR",
        transaction_date="2026-07-06",
        booking_date="2026-07-06",
        counterparty_name="Alex Example",
        description=desc,
        payment_reference="KREF:NOTPROVIDED",
        payment_method="sepa_transfer",
    )
    res = synth_pipeline.analyze_one(req)
    assert res.transaction_type.transaction_type == TransactionType.EXPENSE
    assert res.transaction_type.rule_id == "housing-utility-guard"


def test_deposit_return_stays_unknown_for_clarification(synth_pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import",
        source_record_id="reg-deposit",
        payment_direction="debit",
        amount=300.00,
        currency="EUR",
        transaction_date="2026-10-01",
        counterparty_name="Alex Example",
        description="Alex deposit return",
        payment_method="sepa_transfer",
    )
    res = synth_pipeline.analyze_one(req)
    assert res.transaction_type.transaction_type == TransactionType.UNKNOWN
    assert res.recommendation == Recommendation.REQUEST_CLARIFICATION


# Knowledge loader & canonical 15-category taxonomy enforcement
def test_engine_knowledge_path_env_loads_and_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.json"
    monkeypatch.setenv("ENGINE_KNOWLEDGE_PATH", str(missing))
    with pytest.raises(RuntimeError, match="not found"):
        create_app()

    synth_copy = tmp_path / "custom.json"
    synth_copy.write_text((FIXTURES_DIR / "synthetic_knowledge.json").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("ENGINE_KNOWLEDGE_PATH", str(synth_copy))
    loaded_app = create_app()
    assert len(loaded_app.state.repository.get_merchant_aliases()) >= 1


def test_verified_knowledge_file_uses_strict_canonical_15_taxonomy() -> None:
    if not REAL_KNOWLEDGE_PATH.is_file():
        pytest.skip("Gitignored verified_knowledge.json not present in this environment")
    raw = json.loads(REAL_KNOWLEDGE_PATH.read_text(encoding="utf-8"))
    repo = InMemoryKnowledgeRepository.from_json_file(REAL_KNOWLEDGE_PATH)
    for m in repo.get_verified_category_mappings():
        assert m.category in APPROVED_CATEGORY_SET, f"Invalid category: {m.category}"
    assert raw.get("unverified_ai_suggestions", []) == []
    assert len(repo.get_own_account_aliases()) >= 1

    p = TransactionIntelligencePipeline(repo)
    # Spot-check PAYONE -> Kaufland -> Groceries, Finion -> EASYFITNESS -> Health, Remitly -> third_party_transfer
    r_payone = p.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="vk-1",
        payment_direction="debit", amount=15.0, currency="EUR",
        booking_date="2026-12-01", counterparty_name="PAYONE GmbH",
        description="Kaufland dankt fuer deinen Einkauf Bluecode ID ABC123",
        payment_method="direct_debit",
    ))
    assert r_payone.processor.processor_name == "PAYONE GmbH"
    assert r_payone.merchant.status == MerchantResolutionStatus.RESOLVED_VIA_PROCESSOR
    assert r_payone.merchant.display_name == "Kaufland"
    assert r_payone.classification.status == ClassificationStatus.CLASSIFIED
    assert r_payone.classification.category == "Groceries"

    r_finion = p.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="vk-2",
        payment_direction="debit", amount=29.90, currency="EUR",
        booking_date="2026-12-01", counterparty_name="Finion Capital GmbH",
        description="Einzug fuer EASYFITNESS Example City/EASYFITNESS",
        payment_method="direct_debit",
    ))
    assert r_finion.processor.processor_name == "Finion Capital GmbH"
    assert r_finion.merchant.display_name == "EASYFITNESS"
    assert r_finion.classification.category == "Health"

    r_remit = p.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="vk-3",
        payment_direction="debit", amount=200.0, currency="EUR",
        booking_date="2026-12-01", counterparty_name="Demo Person",
        description="Remitly//Cork/IE 01-12-2026T10:00:00",
        payment_method="card",
    ))
    assert r_remit.processor.processor_name == "Remitly"
    assert r_remit.transaction_type.transaction_type == TransactionType.THIRD_PARTY_TRANSFER
    assert r_remit.recommendation == Recommendation.EXCLUDE_NON_EXPENSE
