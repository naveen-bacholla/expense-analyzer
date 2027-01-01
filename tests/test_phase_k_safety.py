"""Phase K-L regression tests: blank SEPA safety, shared-expense guard, & 4 synthetic categories.

NOTE: The Entertainment, Education, Gifts, and Other tests below are SYNTHETIC FUNCTIONAL TESTS
verifying canonical-taxonomy support and pipeline wiring only — NOT evidence of real-world accuracy.
"""
from __future__ import annotations
from pathlib import Path
import pytest
from app.models.knowledge import MerchantAlias, MerchantCategoryMapping
from app.models.transaction import TransactionRequest
from app.policies.taxonomy import (
    APPROVED_CATEGORY_SET,
    ClassificationStatus,
    Recommendation,
    TransactionType,
)
from app.repositories.knowledge_repository import InMemoryKnowledgeRepository
from app.services.pipeline import TransactionIntelligencePipeline

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture()
def synth_pipeline() -> TransactionIntelligencePipeline:
    repo = InMemoryKnowledgeRepository.from_json_file(FIXTURES_DIR / "synthetic_knowledge.json")
    return TransactionIntelligencePipeline(repo)


# 1. All three blank-description SEPA cases (#33 €3, #56 €12, #194 €700) + redacted placeholder
@pytest.mark.parametrize(
    "rec_id,amount,desc,ref",
    [
        ("pk-sepa-33", 3.00, "", "KREF:NOTPROVIDED"),
        ("pk-sepa-56", 12.00, "   ", "KREF:NOTPROVIDED"),
        ("pk-sepa-194", 700.00, "", "KREF:NOTPROVIDED"),
        ("pk-sepa-redacted", 200.00, "", "KREF:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa1"),
        ("pk-sepa-none", 50.00, None, None),
    ],
)
def test_blank_description_sepa_never_auto_excluded(
    synth_pipeline: TransactionIntelligencePipeline,
    rec_id: str,
    amount: float,
    desc: str | None,
    ref: str | None,
) -> None:
    res = synth_pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import",
        source_record_id=rec_id,
        payment_direction="debit",
        amount=amount,
        currency="EUR",
        booking_date="2026-12-10",
        counterparty_name="Alex Example",
        description=desc,
        payment_reference=ref,
        payment_method="sepa_transfer",
    ))
    assert res.transaction_type.transaction_type == TransactionType.UNKNOWN
    assert res.transaction_type.rule_id == "p2p-blank-description-guard"
    assert res.classification.category is None
    assert res.recommendation == Recommendation.REQUEST_CLARIFICATION
    assert res.recommendation != Recommendation.EXCLUDE_NON_EXPENSE
    assert res.confidence.confidence_score is None


# 2. Shared-expense / reimbursement handling (#108 + related explicit cues)
@pytest.mark.parametrize(
    "desc",
    [
        "chicken money to alex",
        "lunch money",
        "grocery reimbursement",
        "food money for group",
        "reimbursement for tickets",
    ],
)
def test_shared_expense_reimbursement_requests_clarification(
    synth_pipeline: TransactionIntelligencePipeline,
    desc: str,
) -> None:
    res = synth_pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import",
        source_record_id=f"pk-shared-{desc[:8]}",
        payment_direction="debit",
        amount=5.00,
        currency="EUR",
        booking_date="2026-12-17",
        counterparty_name="Sam Sample",
        description=desc,
        payment_method="sepa_transfer",
    ))
    assert res.transaction_type.transaction_type == TransactionType.UNKNOWN
    assert res.transaction_type.rule_id == "p2p-shared-expense-guard"
    assert res.classification.category is None
    assert res.recommendation == Recommendation.REQUEST_CLARIFICATION
    assert res.confidence.confidence_score is None


# Ensure non-expense / unrelated P2P transfers are NOT treated as shared expenses
@pytest.mark.parametrize("desc", ["birthday gift", "family support", "private transfer"])
def test_unrelated_p2p_not_treated_as_shared_expense(
    synth_pipeline: TransactionIntelligencePipeline,
    desc: str,
) -> None:
    res = synth_pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import",
        source_record_id=f"pk-p2p-{desc[:8]}",
        payment_direction="debit",
        amount=40.00,
        currency="EUR",
        booking_date="2026-12-17",
        counterparty_name="Sam Sample",
        description=desc,
        payment_method="sepa_transfer",
    ))
    assert res.transaction_type.transaction_type == TransactionType.THIRD_PARTY_TRANSFER
    assert res.transaction_type.rule_id == "p2p-heuristic"
    assert res.classification.category is None
    assert res.confidence.confidence_score is None


# 3. SYNTHETIC FUNCTIONAL TESTS ONLY for the 4 canonical categories lacking historical coverage
@pytest.mark.parametrize(
    "merchant,alias_pat,category",
    [
        ("SynthCinema", "synthcinema", "Entertainment"),
        ("SynthAcademy", "synthacademy", "Education"),
        ("SynthGiftShop", "synthgiftshop", "Gifts"),
        ("SynthMiscVendor", "synthmiscvendor", "Other"),
    ],
)
def test_synthetic_functional_coverage_for_uncovered_canonical_categories(
    merchant: str,
    alias_pat: str,
    category: str,
) -> None:
    assert category in APPROVED_CATEGORY_SET
    repo = InMemoryKnowledgeRepository(
        aliases=[
            MerchantAlias(
                alias_id=f"syn-{alias_pat}",
                canonical_merchant_id=f"m-{alias_pat}",
                canonical_name=merchant,
                alias_pattern=alias_pat,
                match_type="exact",
                verified=True,
                source="synthetic_functional_test_only",
            )
        ],
        category_mappings=[
            MerchantCategoryMapping(
                mapping_id=f"syn-c-{alias_pat}",
                canonical_merchant_id=f"m-{alias_pat}",
                canonical_name=merchant,
                category=category,
                default_purpose=f"Synthetic functional test ({category})",
                verified=True,
                source="synthetic_functional_test_only",
            )
        ],
    )
    res = TransactionIntelligencePipeline(repo).analyze_one(TransactionRequest(
        source_channel="csv_import",
        source_record_id=f"syn-tx-{alias_pat}",
        payment_direction="debit",
        amount=19.99,
        currency="EUR",
        booking_date="2026-12-20",
        counterparty_name=merchant,
        description=f"{merchant}//BERLIN/DE 20-12-2026T15:00:00",
        payment_method="card",
    ))
    assert res.transaction_type.transaction_type == TransactionType.EXPENSE
    assert res.classification.status == ClassificationStatus.CLASSIFIED
    assert res.classification.category == category
    assert res.recommendation == Recommendation.ACCEPT_SUGGESTION
    assert res.confidence.confidence_score is None
