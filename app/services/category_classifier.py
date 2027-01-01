"""Expense-category classification strictly constrained to approved taxonomy & verified mappings."""
from __future__ import annotations
from app.models.analysis import CategoryResult, EvidenceItem, MerchantResolution, TransactionTypeResult, UnverifiedSuggestionNote
from app.models.transaction import NormalizedTransaction
from app.policies.taxonomy import ClassificationStatus, MerchantResolutionStatus, NON_EXPENSE_TYPES, TransactionType, is_approved_category
from app.repositories.knowledge_repository import KnowledgeRepository
from app.services.normalizer import normalize_text

def classify_category(tx: NormalizedTransaction, merchant: MerchantResolution, tx_type: TransactionTypeResult, repo: KnowledgeRepository) -> tuple[CategoryResult, list[UnverifiedSuggestionNote], list[EvidenceItem], list[str]]:
    evidence: list[EvidenceItem] = []
    warnings: list[str] = []
    unverified_notes: list[UnverifiedSuggestionNote] = []
    lookup_keys = [merchant.normalized_name or ""] + [normalize_text(c) for c in merchant.candidates]
    seen_sids: set[str] = set()
    for key in lookup_keys:
        if not key:
            continue
        for s in repo.get_unverified_ai_suggestions(key):
            if s.suggestion_id in seen_sids:
                continue
            seen_sids.add(s.suggestion_id)
            unverified_notes.append(UnverifiedSuggestionNote(
                suggestion_id=s.suggestion_id, provider=s.provider,
                suggested_merchant_name=s.suggested_merchant_name, suggested_category=s.suggested_category,
                suggested_transaction_type=s.suggested_transaction_type, rationale=s.rationale, used_for_decision=False,
            ))
            evidence.append(EvidenceItem(
                stage="category_classification", signal="unverified_suggestion_ignored",
                detail=f"Ignored unverified AI suggestion '{s.suggestion_id}' ({s.suggested_category}) per knowledge safety policy.",
                source=f"unverified:{s.suggestion_id}", verified=False,
            ))
    if tx_type.transaction_type in NON_EXPENSE_TYPES:
        return CategoryResult(status=ClassificationStatus.NOT_APPLICABLE, category=None, reason=f"Expense category not applicable for transaction type '{tx_type.transaction_type.value}'."), unverified_notes, evidence, warnings
    if tx_type.transaction_type == TransactionType.BANK_FEE:
        evidence.append(EvidenceItem(stage="category_classification", signal="bank_fee_taxonomy_mapping", detail="Mapped transaction_type 'bank_fee' to approved category 'Fees & Taxes'.", source="taxonomy_policy", verified=True))
        return CategoryResult(status=ClassificationStatus.CLASSIFIED, category="Fees & Taxes", purpose_hint="Bank fee / account charge", mapping_id=tx_type.rule_id, reason="Bank fees map directly to approved category 'Fees & Taxes'."), unverified_notes, evidence, warnings
    if tx_type.transaction_type == TransactionType.UNKNOWN:
        return CategoryResult(status=ClassificationStatus.UNCLASSIFIED, category=None, reason="Transaction type is unknown; expense category cannot be assigned."), unverified_notes, evidence, warnings
    if merchant.status == MerchantResolutionStatus.AMBIGUOUS:
        return CategoryResult(status=ClassificationStatus.ABSTAINED, category=None, reason="Merchant identity is ambiguous; abstaining from category assignment."), unverified_notes, evidence, warnings
    if not merchant.canonical_merchant_id:
        return CategoryResult(status=ClassificationStatus.UNCLASSIFIED, category=None, reason="Merchant is unresolved or has no verified category mapping."), unverified_notes, evidence, warnings
    mappings = [m for m in repo.get_verified_category_mappings() if m.canonical_merchant_id == merchant.canonical_merchant_id]
    if not mappings:
        return CategoryResult(status=ClassificationStatus.UNCLASSIFIED, category=None, reason=f"No verified category mapping found for merchant '{merchant.display_name}'."), unverified_notes, evidence, warnings
    distinct_cats = {m.category for m in mappings}
    if len(distinct_cats) > 1:
        warnings.append(f"CONFLICTING_CATEGORY_MAPPINGS: Merchant '{merchant.display_name}' maps to multiple categories {sorted(distinct_cats)}.")
        return CategoryResult(status=ClassificationStatus.ABSTAINED, category=None, reason=f"Conflicting verified category mappings for '{merchant.display_name}'."), unverified_notes, evidence, warnings
    chosen = mappings[0]
    if not is_approved_category(chosen.category):
        warn = f"UNSUPPORTED_CATEGORY_REJECTED: Mapping '{chosen.mapping_id}' proposed '{chosen.category}', which is not in the approved taxonomy."
        warnings.append(warn)
        evidence.append(EvidenceItem(stage="category_classification", signal="unsupported_category_rejected", detail=warn, source=f"knowledge:{chosen.mapping_id}", verified=True))
        return CategoryResult(status=ClassificationStatus.UNCLASSIFIED, category=None, rejected_candidate_category=chosen.category, mapping_id=chosen.mapping_id, reason=warn), unverified_notes, evidence, warnings
    evidence.append(EvidenceItem(stage="category_classification", signal="verified_merchant_category_mapping", detail=f"Mapped verified merchant '{merchant.display_name}' -> '{chosen.category}' ({chosen.mapping_id}).", source=f"knowledge:{chosen.mapping_id}", verified=True))
    return CategoryResult(status=ClassificationStatus.CLASSIFIED, category=chosen.category, purpose_hint=chosen.default_purpose, mapping_id=chosen.mapping_id, reason=f"Verified mapping '{chosen.mapping_id}' assigns '{merchant.display_name}' to '{chosen.category}'."), unverified_notes, evidence, warnings
