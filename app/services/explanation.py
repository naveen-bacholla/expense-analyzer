"""Recommendation selection, human-readable explanation, and safety envelope."""
from __future__ import annotations
from app.models.analysis import (
    CategoryResult, ConfidenceAssessment, DuplicateAnalysis, EvidenceItem,
    GovernanceInfo, MerchantResolution, ProcessorResolution, TransactionTypeResult,
)
from app.policies.safety import build_governance_metadata, enforce_response_safety, mask_own_account_aliases, mask_sensitive_text
from app.policies.taxonomy import (
    ClassificationStatus, DuplicateStatus, EvidenceStrength,
    MerchantResolutionStatus, Recommendation, TransactionType,
)

def build_recommendation_and_explanation(
    processor: ProcessorResolution,
    merchant: MerchantResolution,
    tx_type: TransactionTypeResult,
    classification: CategoryResult,
    duplicate: DuplicateAnalysis,
    confidence: ConfidenceAssessment,
    evidence: list[EvidenceItem],
    warnings: list[str],
    own_account_aliases: list[str] | None = None,
) -> tuple[Recommendation, str, list[EvidenceItem], list[str], GovernanceInfo]:
    all_warnings = list(warnings)
    all_warnings.extend(enforce_response_safety(tx_type.transaction_type, classification.category, [e.detail for e in evidence]))

    has_safety_or_conflict = bool(tx_type.conflicting_signals) or any(
        w.startswith(("SAFETY_TAXONOMY_VIOLATION", "UNSUPPORTED_CATEGORY_REJECTED", "CONFLICTING_CATEGORY_MAPPINGS"))
        for w in all_warnings
    )
    has_missing_date_insufficient = duplicate.status == DuplicateStatus.INSUFFICIENT_EVIDENCE and any(w.startswith("MISSING_DATE") for w in all_warnings)

    if duplicate.status in {DuplicateStatus.EXACT_DUPLICATE, DuplicateStatus.PROBABLE_DUPLICATE, DuplicateStatus.POSSIBLE_CROSS_SOURCE_DUPLICATE}:
        rec = Recommendation.FLAG_DUPLICATE_REVIEW
    elif has_safety_or_conflict:
        rec = Recommendation.MANUAL_REVIEW
    elif merchant.status == MerchantResolutionStatus.AMBIGUOUS:
        rec = Recommendation.ABSTAIN
    elif has_missing_date_insufficient:
        rec = Recommendation.REQUEST_CLARIFICATION
    elif tx_type.transaction_type in {TransactionType.INCOME, TransactionType.REFUND, TransactionType.REVERSAL, TransactionType.OWN_TRANSFER, TransactionType.THIRD_PARTY_TRANSFER}:
        rec = Recommendation.EXCLUDE_NON_EXPENSE
    elif tx_type.transaction_type in {TransactionType.UNKNOWN, TransactionType.CASH_WITHDRAWAL}:
        rec = Recommendation.REQUEST_CLARIFICATION
    elif classification.status == ClassificationStatus.CLASSIFIED and confidence.evidence_strength == EvidenceStrength.STRONG:
        rec = Recommendation.ACCEPT_SUGGESTION
    elif classification.status in {ClassificationStatus.UNCLASSIFIED, ClassificationStatus.ABSTAINED}:
        rec = Recommendation.REQUEST_CLARIFICATION
    else:
        rec = Recommendation.MANUAL_REVIEW

    parts: list[str] = []
    if processor.detected and processor.processor_name:
        parts.append(f"Processor={processor.processor_name}")
    if merchant.display_name:
        parts.append(f"Merchant={merchant.display_name} ({merchant.status.value})")
    elif merchant.candidates:
        parts.append(f"Merchant=unresolved (candidates: {', '.join(merchant.candidates)})")
    else:
        parts.append(f"Merchant={merchant.status.value}")
    parts.append(f"Type={tx_type.transaction_type.value}")
    parts.append(f"Category={classification.category if classification.category else classification.status.value}")
    parts.append(f"Duplicate={duplicate.status.value}")
    parts.append(f"Strength={confidence.evidence_strength.value}")
    parts.append(f"Recommendation={rec.value}")

    def _safe_text(val: str) -> str:
        return mask_own_account_aliases(mask_sensitive_text(val) or "", own_account_aliases) or ""

    explanation = _safe_text(" | ".join(parts) + f". {tx_type.reason} {classification.reason} {duplicate.reason}")
    sanitized_evidence = [
        EvidenceItem(stage=e.stage, signal=e.signal, detail=_safe_text(e.detail), source=e.source, verified=e.verified)
        for e in evidence
    ]
    sanitized_warnings = [_safe_text(w) for w in all_warnings]
    governance = GovernanceInfo.model_validate(build_governance_metadata())
    return rec, explanation, sanitized_evidence, sanitized_warnings, governance
