"""Explainable, honestly uncalibrated confidence assessment."""
from __future__ import annotations
from app.config import settings
from app.models.analysis import CategoryResult, ConfidenceAssessment, DuplicateAnalysis, MerchantResolution, TransactionTypeResult
from app.policies.taxonomy import ClassificationStatus, DuplicateStatus, EvidenceStrength, MerchantResolutionStatus, TransactionType

def assess_confidence(
    merchant: MerchantResolution,
    tx_type: TransactionTypeResult,
    classification: CategoryResult,
    duplicate: DuplicateAnalysis,
    warnings: list[str],
    has_unverified_suggestions: bool,
) -> ConfidenceAssessment:
    notes: list[str] = []
    if not settings.calibrated_confidence_enabled:
        notes.append("confidence_score is null because this prototype has no empirically calibrated historical benchmark dataset.")

    has_conflict = bool(tx_type.conflicting_signals) or any("CONFLICTING" in w or "UNSUPPORTED_CATEGORY" in w or "SAFETY_TAXONOMY" in w for w in warnings)
    has_dup_risk = duplicate.status in {DuplicateStatus.EXACT_DUPLICATE, DuplicateStatus.PROBABLE_DUPLICATE, DuplicateStatus.POSSIBLE_CROSS_SOURCE_DUPLICATE}
    has_missing_date_insufficient = duplicate.status == DuplicateStatus.INSUFFICIENT_EVIDENCE and any(w.startswith("MISSING_DATE") for w in warnings)
    has_date_discrepancy = any(w.startswith("DATE_DISCREPANCY") for w in warnings)

    if has_conflict:
        strength = EvidenceStrength.WEAK
        notes.append("Conflicting or policy-rejected signals downgrade evidence strength.")
    elif tx_type.transaction_type == TransactionType.UNKNOWN:
        strength = EvidenceStrength.NONE
        notes.append("Insufficient evidence to determine transaction type.")
    elif has_missing_date_insufficient:
        strength = EvidenceStrength.WEAK
        notes.append("Missing transaction/booking date caused insufficient duplicate evidence; downgraded from strong.")
    elif tx_type.transaction_type == TransactionType.CASH_WITHDRAWAL:
        strength = EvidenceStrength.MODERATE
        notes.append("ATM withdrawal type is clear, but underlying spending purpose is unknown.")
    elif tx_type.transaction_type in {TransactionType.OWN_TRANSFER, TransactionType.INCOME, TransactionType.REFUND, TransactionType.REVERSAL, TransactionType.BANK_FEE}:
        strength = EvidenceStrength.MODERATE if (has_dup_risk or has_date_discrepancy) else EvidenceStrength.STRONG
        notes.append(f"Non-expense/fee type '{tx_type.transaction_type.value}' supported by verified deterministic rule.")
    elif tx_type.transaction_type == TransactionType.THIRD_PARTY_TRANSFER:
        strength = EvidenceStrength.MODERATE
        notes.append("Third-party transfer identified; recipient purpose may still need user context.")
    elif merchant.status == MerchantResolutionStatus.AMBIGUOUS:
        strength = EvidenceStrength.WEAK
        notes.append("Multiple verified merchants matched; abstaining from guessing.")
    elif classification.status == ClassificationStatus.CLASSIFIED and merchant.status in {MerchantResolutionStatus.RESOLVED_EXACT, MerchantResolutionStatus.RESOLVED_ALIAS, MerchantResolutionStatus.RESOLVED_VIA_PROCESSOR}:
        strength = EvidenceStrength.MODERATE if (has_dup_risk or has_date_discrepancy) else EvidenceStrength.STRONG
        notes.append("Verified merchant identity and verified approved-taxonomy mapping agree.")
    elif has_unverified_suggestions:
        strength = EvidenceStrength.WEAK
        notes.append("Only unverified AI suggestion exists; unverified suggestions never elevate evidence strength.")
    else:
        strength = EvidenceStrength.NONE
        notes.append("No verified merchant/category mapping matched.")

    if has_dup_risk:
        notes.append(f"Duplicate risk flag '{duplicate.status.value}' requires review prior to ledger commit.")
    if has_date_discrepancy:
        notes.append("Embedded description timestamp conflicts with supplied transaction_date; verify effective date.")

    return ConfidenceAssessment(confidence_score=None, is_calibrated=False, evidence_strength=strength, notes=notes)
