"""Approved expense taxonomy, prototype legacy proposals, and WF-04 flow mapping."""
from __future__ import annotations
from enum import StrEnum

class TransactionType(StrEnum):
    EXPENSE = "expense"
    INCOME = "income"
    REFUND = "refund"
    REVERSAL = "reversal"
    OWN_TRANSFER = "own_transfer"
    THIRD_PARTY_TRANSFER = "third_party_transfer"
    BANK_FEE = "bank_fee"
    CASH_WITHDRAWAL = "cash_withdrawal"
    UNKNOWN = "unknown"

class MerchantResolutionStatus(StrEnum):
    RESOLVED_EXACT = "resolved_exact"
    RESOLVED_ALIAS = "resolved_alias"
    RESOLVED_VIA_PROCESSOR = "resolved_via_processor"
    RESOLVED_HEURISTIC = "resolved_heuristic"
    AMBIGUOUS = "ambiguous"
    UNRESOLVED = "unresolved"
    NOT_APPLICABLE = "not_applicable"

class ClassificationStatus(StrEnum):
    CLASSIFIED = "classified"
    PROVISIONAL = "provisional"
    UNCLASSIFIED = "unclassified"
    NOT_APPLICABLE = "not_applicable"
    ABSTAINED = "abstained"

class DuplicateStatus(StrEnum):
    UNIQUE = "unique"
    EXACT_DUPLICATE = "exact_duplicate"
    PROBABLE_DUPLICATE = "probable_duplicate"
    POSSIBLE_CROSS_SOURCE_DUPLICATE = "possible_cross_source_duplicate"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"

class Recommendation(StrEnum):
    ACCEPT_SUGGESTION = "accept_suggestion"
    REQUEST_CLARIFICATION = "request_clarification"
    FLAG_DUPLICATE_REVIEW = "flag_duplicate_review"
    EXCLUDE_NON_EXPENSE = "exclude_non_expense"
    MANUAL_REVIEW = "manual_review"
    ABSTAIN = "abstain"

class EvidenceStrength(StrEnum):
    STRONG = "strong"
    MODERATE = "moderate"
    WEAK = "weak"
    NONE = "none"

# Canonical 15-category Expense Analyzer taxonomy (retained unchanged).
APPROVED_EXPENSE_CATEGORIES: tuple[str, ...] = (
    "Groceries", "Dining & Coffee", "Transport", "Rent & Housing", "Utilities",
    "Subscriptions", "Shopping", "Health", "Entertainment", "Education",
    "Travel", "Personal Care", "Gifts", "Fees & Taxes", "Other",
)
APPROVED_CATEGORY_SET: frozenset[str] = frozenset(APPROVED_EXPENSE_CATEGORIES)

# Prototype-only explicit mapping proposals for legacy WF-04 rule labels.
# Production category_rules and settings are NEVER modified by this module.
LEGACY_CATEGORY_MAPPING_PROPOSALS: dict[str, str] = {
    "Fitness": "Health",
    "Dining": "Dining & Coffee",
    "Internet / Utilities": "Utilities",
    "Mobile / Telecom": "Utilities",
}

# Mapping from the engine's 9 transaction types to WF-04's existing 5 flow_type values.
# Shadow comparison records always retain the original 9-value engine transaction_type separately.
ENGINE_TYPE_TO_WF04_FLOW_TYPE: dict[TransactionType, str] = {
    TransactionType.EXPENSE: "expense",
    TransactionType.BANK_FEE: "expense",
    TransactionType.INCOME: "income",
    TransactionType.REFUND: "refund",
    TransactionType.REVERSAL: "refund",
    TransactionType.OWN_TRANSFER: "own_transfer",
    TransactionType.THIRD_PARTY_TRANSFER: "unknown",
    TransactionType.CASH_WITHDRAWAL: "unknown",
    TransactionType.UNKNOWN: "unknown",
}

NON_EXPENSE_TYPES: frozenset[TransactionType] = frozenset({
    TransactionType.INCOME, TransactionType.REFUND, TransactionType.REVERSAL,
    TransactionType.OWN_TRANSFER, TransactionType.THIRD_PARTY_TRANSFER,
    TransactionType.CASH_WITHDRAWAL,
})

def is_approved_category(category: str | None) -> bool:
    return category is not None and category in APPROVED_CATEGORY_SET

def map_legacy_category_proposal(raw_category: str | None) -> tuple[str | None, bool]:
    """Map a legacy label via explicit prototype proposals; returns (canonical_or_none, was_mapped)."""
    if raw_category is None:
        return None, False
    if raw_category in APPROVED_CATEGORY_SET:
        return raw_category, False
    if raw_category in LEGACY_CATEGORY_MAPPING_PROPOSALS:
        return LEGACY_CATEGORY_MAPPING_PROPOSALS[raw_category], True
    return None, False

def map_engine_type_to_wf04_flow(transaction_type: TransactionType) -> str:
    return ENGINE_TYPE_TO_WF04_FLOW_TYPE.get(transaction_type, "unknown")

def validate_category_for_type(transaction_type: TransactionType, category: str | None) -> tuple[bool, str | None]:
    if category is None:
        return True, None
    if not is_approved_category(category):
        return False, f"Unsupported category '{category}' is not in the approved taxonomy."
    if transaction_type in NON_EXPENSE_TYPES:
        return False, f"Transaction type '{transaction_type.value}' must not be assigned expense category '{category}'."
    if transaction_type == TransactionType.UNKNOWN:
        return False, f"Transaction type 'unknown' must not be assigned expense category '{category}'."
    return True, None
