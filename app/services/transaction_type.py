"""Deterministic transaction-type classification respecting strict flow separation."""
from __future__ import annotations
import re
from app.models.analysis import EvidenceItem, MerchantResolution, ProcessorResolution, TransactionTypeResult
from app.models.transaction import NormalizedTransaction
from app.policies.taxonomy import MerchantResolutionStatus, TransactionType
from app.repositories.knowledge_repository import KnowledgeRepository
from app.services.normalizer import normalize_text

_PERSONAL_NAME_RE = re.compile(r"^[a-z]{2,20}(?:\s+[a-z]{2,20}){1,2}$")
_BUSINESS_HINT_RE = re.compile(
    r"\b(gmbh|ag|kg|ohg|ug|ltd|llc|inc|co|markt|market|shop|store|cafe|bistro|restaurant|hotel|apotheke|fitness|club|telecom|saas|cloud|bahn|express|hostel|kiosk|airlines|drogerie|pharm|bank|stadtwerke)\b",
    re.IGNORECASE,
)
# Explicit housing/utility payment cues — must never be auto-excluded as P2P transfers.
_STRONG_RENT_UTILITY_RE = re.compile(
    r"\b(kaltmiete|warmmiete|nebenkosten|room\s+rent|monthly\s+rent|house\s+rent|"
    r"rent\s*[-\u2013/:+]?\s*(?:jan(?:uary|uar)?|feb(?:ruary|ruar)?|m[äa]r(?:ch|z)|maerz|apr(?:il)?|ma[iy]|jun(?:e|i)?|jul(?:y|i)?|aug(?:ust)?|sep(?:t|tember)?|o[ck]t(?:ober)?|nov(?:ember)?|de[cz](?:ember)?)|"
    r"miete|stromrechnung|electricity\s+bill|water\s+bill|wasserrechnung|gasrechnung|heizkosten|internet\s+bill)\b",
    re.IGNORECASE,
)
_PLACEHOLDER_TOKEN_RE = re.compile(
    r"\b(?:kref|eref|mref|cred|notprovided|not|provided|redacted)\b",
    re.IGNORECASE,
)
# Explicit shared-expense / reimbursement cues (conservative; does NOT catch every P2P transfer
# and preserves existing "dinner split" test contract). Routes to UNKNOWN + clarification rather
# than auto-excluding as non-expense or forcing an unverified category.
_SHARED_EXPENSE_REIMBURSEMENT_RE = re.compile(
    r"\b(?:chicken|grocer(?:y|ies)|food|lunch|dinner|breakfast|coffee|pizza|meal|drinks?|fuel|petrol|benzin|essen|einkauf|uber|taxi|ride)\s+(?:money|geld|reimbursement|refund|payback|anteil|kosten)\b"
    r"|\b(?:reimburs\w*|payback\s+for|money\s+for\s+(?:chicken|grocer(?:y|ies)|food|lunch|dinner|breakfast|coffee|pizza|meal|drinks?|fuel|petrol|benzin|essen|einkauf|tickets?))\b",
    re.IGNORECASE,
)

def _has_substantive_p2p_text(desc_norm: str, ref_norm: str) -> bool:
    cleaned = _PLACEHOLDER_TOKEN_RE.sub(" ", f"{desc_norm} {ref_norm}")
    cleaned = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    return len(cleaned) >= 2

_WEAK_HOUSING_BILL_RE = re.compile(
    r"\b(rent|bill|rechnung|utilities|utility|water|wasser|strom|electricity|gas|heating|heizung|internet|kaution|deposit)\b",
    re.IGNORECASE,
)

def classify_transaction_type(tx: NormalizedTransaction, processor: ProcessorResolution, merchant: MerchantResolution, repo: KnowledgeRepository) -> tuple[TransactionTypeResult, list[EvidenceItem]]:
    evidence: list[EvidenceItem] = []
    combined = normalize_text(" ".join(p for p in (tx.counterparty_raw_masked or "", tx.description_masked, tx.payment_reference_masked) if p))
    own_aliases = [normalize_text(a) for a in repo.get_own_account_aliases() if a.strip()]
    alias_hit = next((a for a in own_aliases if a and (a == tx.counterparty_normalized or a in tx.description_normalized)), None)
    if tx.own_account_match_hint or (alias_hit and (tx.payment_method in {"sepa_transfer", "unknown"} or any(k in combined for k in ("transfer", "konto", "mastercard")))):
        reason = "Explicit own-account match hint supplied." if tx.own_account_match_hint else "Matched verified own-account alias."
        evidence.append(EvidenceItem(stage="transaction_type", signal="own_transfer_match", detail=reason, source="own_account_policy", verified=True))
        return TransactionTypeResult(transaction_type=TransactionType.OWN_TRANSFER, rule_id="own-account-policy", reason=reason), evidence
    matches = []
    for mapping in repo.get_transaction_type_mappings():
        if mapping.direction_filter != "any" and mapping.direction_filter != tx.payment_direction:
            continue
        hit = (normalize_text(mapping.pattern) in combined) if mapping.match_type == "contains" else bool(re.search(mapping.pattern, combined, re.IGNORECASE))
        if hit:
            matches.append(mapping)
    distinct_types = {m.transaction_type for m in matches}
    if len(distinct_types) > 1:
        conflicts = sorted(t.value for t in distinct_types)
        reason = f"Conflicting transaction-type indicators detected: {', '.join(conflicts)}."
        evidence.append(EvidenceItem(stage="transaction_type", signal="conflicting_type_signals", detail=reason, source="transaction_type_classifier", verified=True))
        return TransactionTypeResult(transaction_type=TransactionType.UNKNOWN, reason=reason, conflicting_signals=conflicts), evidence
    if len(matches) >= 1:
        top = matches[0]
        reason = f"Matched verified type rule '{top.name}' ({top.mapping_id})."
        evidence.append(EvidenceItem(stage="transaction_type", signal=f"type_rule:{top.transaction_type.value}", detail=reason, source=f"knowledge:{top.mapping_id}", verified=True))
        return TransactionTypeResult(transaction_type=top.transaction_type, rule_id=top.mapping_id, reason=reason), evidence
    if tx.payment_method == "atm_cash" and tx.payment_direction == "debit":
        reason = "Debit transaction with payment_method='atm_cash' classified as ATM cash withdrawal (underlying cash spending purpose unknown)."
        evidence.append(EvidenceItem(stage="transaction_type", signal="payment_method_atm_cash", detail=reason, source="transaction_type_classifier", verified=True))
        return TransactionTypeResult(transaction_type=TransactionType.CASH_WITHDRAWAL, rule_id="payment-method-atm-cash", reason=reason), evidence
    if processor.is_remittance_service and tx.payment_direction == "debit":
        reason = f"Remittance service '{processor.processor_name}' indicates a third-party money transfer rather than an ordinary retail expense."
        evidence.append(EvidenceItem(stage="transaction_type", signal="remittance_third_party_transfer", detail=reason, source=f"knowledge:{processor.processor_id}", verified=True))
        return TransactionTypeResult(transaction_type=TransactionType.THIRD_PARTY_TRANSFER, rule_id=processor.processor_id, reason=reason), evidence
    if tx.payment_direction == "unknown":
        reason = "Payment direction is unknown; cannot determine transaction type."
        evidence.append(EvidenceItem(stage="transaction_type", signal="unknown_direction", detail=reason, source="transaction_type_classifier", verified=True))
        return TransactionTypeResult(transaction_type=TransactionType.UNKNOWN, reason=reason), evidence
    if tx.payment_direction == "credit":
        reason = "Incoming credit lacks verified income, refund, reversal, or own-transfer evidence; must not default to income."
        evidence.append(EvidenceItem(stage="transaction_type", signal="unidentified_credit", detail=reason, source="transaction_type_classifier", verified=True))
        return TransactionTypeResult(transaction_type=TransactionType.UNKNOWN, reason=reason), evidence

    cand_norm = tx.counterparty_normalized
    looks_like_person = bool(cand_norm and _PERSONAL_NAME_RE.match(cand_norm) and not _BUSINESS_HINT_RE.search(combined))
    is_resolved_commercial = merchant.status in {MerchantResolutionStatus.RESOLVED_EXACT, MerchantResolutionStatus.RESOLVED_ALIAS, MerchantResolutionStatus.RESOLVED_VIA_PROCESSOR}

    # Protect rent / utility payments to individuals from incorrect P2P exclusion.
    if tx.payment_method == "sepa_transfer" and looks_like_person and not is_resolved_commercial:
        desc_ref_norm = f"{tx.description_normalized} {tx.payment_reference_normalized}".strip()
        if not _has_substantive_p2p_text(tx.description_normalized, tx.payment_reference_normalized):
            reason = "Outgoing SEPA payment to an individual has no usable description or payment reference; abstaining from non-expense exclusion and requesting clarification."
            evidence.append(EvidenceItem(stage="transaction_type", signal="p2p_blank_description", detail=reason, source="transaction_type_classifier", verified=True))
            return TransactionTypeResult(transaction_type=TransactionType.UNKNOWN, rule_id="p2p-blank-description-guard", reason=reason), evidence
        if _STRONG_RENT_UTILITY_RE.search(desc_ref_norm):
            reason = "Outgoing SEPA payment to an individual contains explicit rent/utility indicators; retained as expense (not excluded as P2P transfer)."
            evidence.append(EvidenceItem(stage="transaction_type", signal="p2p_rent_or_utility_expense", detail=reason, source="transaction_type_classifier", verified=True))
            return TransactionTypeResult(transaction_type=TransactionType.EXPENSE, rule_id="housing-utility-guard", reason=reason), evidence
        if _WEAK_HOUSING_BILL_RE.search(desc_ref_norm):
            reason = "Outgoing SEPA payment to an individual references housing/bill/deposit terms; not excluded as P2P transfer — requires clarification."
            evidence.append(EvidenceItem(stage="transaction_type", signal="p2p_housing_bill_needs_clarification", detail=reason, source="transaction_type_classifier", verified=True))
            return TransactionTypeResult(transaction_type=TransactionType.UNKNOWN, rule_id="housing-utility-guard", reason=reason), evidence
        if _SHARED_EXPENSE_REIMBURSEMENT_RE.search(tx.description_normalized):
            reason = "Outgoing SEPA payment to an individual references a shared expense or reimbursement; abstaining from automatic exclusion and requesting clarification."
            evidence.append(EvidenceItem(stage="transaction_type", signal="p2p_shared_expense_needs_clarification", detail=reason, source="transaction_type_classifier", verified=True))
            return TransactionTypeResult(transaction_type=TransactionType.UNKNOWN, rule_id="p2p-shared-expense-guard", reason=reason), evidence
        reason = "Outgoing SEPA transfer to an apparent individual without commercial merchant or rent/utility evidence."
        evidence.append(EvidenceItem(stage="transaction_type", signal="p2p_sepa_transfer", detail=reason, source="transaction_type_classifier", verified=True))
        return TransactionTypeResult(transaction_type=TransactionType.THIRD_PARTY_TRANSFER, rule_id="p2p-heuristic", reason=reason), evidence

    if tx.payment_method == "bank_booking" and merchant.status == MerchantResolutionStatus.UNRESOLVED and not merchant.candidates:
        reason = "Bank booking notification lacks merchant and purpose descriptors; cannot confirm whether expense, fee, or transfer."
        evidence.append(EvidenceItem(stage="transaction_type", signal="generic_bank_booking_unknown", detail=reason, source="transaction_type_classifier", verified=True))
        return TransactionTypeResult(transaction_type=TransactionType.UNKNOWN, reason=reason), evidence

    reason = "Outgoing debit consistent with a purchase or service expense."
    evidence.append(EvidenceItem(stage="transaction_type", signal="debit_expense", detail=reason, source="transaction_type_classifier", verified=True))
    return TransactionTypeResult(transaction_type=TransactionType.EXPENSE, reason=reason), evidence
