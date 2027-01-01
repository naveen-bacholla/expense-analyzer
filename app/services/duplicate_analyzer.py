"""Stateless duplicate detection supporting same-channel and cross-source (Gmail vs CSV) analysis."""
from __future__ import annotations
import datetime as dt
from app.config import settings
from app.models.analysis import DuplicateAnalysis, DuplicateMatch, EvidenceItem, MerchantResolution
from app.models.transaction import DuplicateCandidate, NormalizedTransaction
from app.policies.taxonomy import DuplicateStatus
from app.services.normalizer import normalize_text

_PLACEHOLDER_REFS = frozenset({
    "notprovided", "not provided", "redacted",
    "kref notprovided", "eref notprovided", "mref notprovided", "cred notprovided",
    "kref redacted", "eref redacted", "mref redacted", "cred redacted",
})

def _comparable_ref(ref_norm: str) -> str:
    cleaned = (ref_norm or "").strip()
    if not cleaned or cleaned in _PLACEHOLDER_REFS:
        return ""
    return cleaned

def _to_date(val: str | None) -> dt.date | None:
    if not val:
        return None
    try:
        return dt.date.fromisoformat(str(val).strip()[:10])
    except ValueError:
        return None

def analyze_duplicates(
    tx: NormalizedTransaction,
    merchant: MerchantResolution,
    candidates: list[DuplicateCandidate],
) -> tuple[DuplicateAnalysis, list[EvidenceItem]]:
    evidence: list[EvidenceItem] = []
    if not tx.effective_date:
        reason = "Insufficient date evidence on incoming transaction for reliable duplicate comparison."
        evidence.append(EvidenceItem(stage="duplicate_analysis", signal="insufficient_evidence", detail=reason, source="duplicate_analyzer", verified=True))
        return DuplicateAnalysis(status=DuplicateStatus.INSUFFICIENT_EVIDENCE, fingerprint=tx.fingerprint, compared_candidates=len(candidates), matches=[], reason=reason), evidence
    if not candidates:
        reason = "No duplicate candidates provided for comparison."
        return DuplicateAnalysis(status=DuplicateStatus.UNIQUE, fingerprint=tx.fingerprint, compared_candidates=0, matches=[], reason=reason), evidence

    tx_dt = _to_date(tx.effective_date)
    tx_merch_norm = merchant.normalized_name or normalize_text(merchant.candidates[0] if merchant.candidates else "") or tx.counterparty_normalized
    matches: list[DuplicateMatch] = []
    has_insufficient = False

    for cand in candidates:
        missing: list[str] = []
        matched: list[str] = []
        cand_date_str = cand.transaction_date or cand.booking_date
        cand_dt = _to_date(cand_date_str)
        if cand.amount is None:
            missing.append("amount")
        if not cand.currency:
            missing.append("currency")
        if not cand_dt:
            missing.append("date")

        # 1. Exact source_record_id or source_channel + source_message_id match
        if cand.source_record_id == tx.source_record_id:
            matched.append("source_record_id")
            matches.append(DuplicateMatch(candidate_source_record_id=cand.source_record_id, candidate_source_channel=cand.source_channel, status=DuplicateStatus.EXACT_DUPLICATE, date_delta_days=0, matched_fields=matched, missing_fields=missing, reason="Identical source_record_id."))
            continue
        if tx.source_message_id and cand.source_message_id and tx.source_channel == cand.source_channel and tx.source_message_id == cand.source_message_id:
            matched.extend(["source_channel", "source_message_id"])
            matches.append(DuplicateMatch(candidate_source_record_id=cand.source_record_id, candidate_source_channel=cand.source_channel, status=DuplicateStatus.EXACT_DUPLICATE, date_delta_days=0, matched_fields=matched, missing_fields=missing, reason="Identical source_channel and source_message_id."))
            continue

        if missing:
            has_insufficient = True
            matches.append(DuplicateMatch(candidate_source_record_id=cand.source_record_id, candidate_source_channel=cand.source_channel, status=DuplicateStatus.INSUFFICIENT_EVIDENCE, matched_fields=matched, missing_fields=missing, reason=f"Candidate missing required comparable fields: {', '.join(missing)}."))
            continue

        same_amount = abs(float(cand.amount) - tx.amount) <= settings.amount_tolerance
        same_currency = str(cand.currency).upper() == tx.currency
        same_direction = cand.payment_direction == "unknown" or cand.payment_direction == tx.payment_direction
        delta = abs((tx_dt - cand_dt).days) if (tx_dt and cand_dt) else None

        if not (same_amount and same_currency and same_direction and delta is not None and delta <= settings.duplicate_window_days):
            continue

        matched.extend(["amount", "currency", "date_window"])
        if cand.payment_direction == tx.payment_direction:
            matched.append("payment_direction")

        cand_merch = normalize_text(cand.merchant_hint or cand.counterparty_name or "")
        cand_ref = normalize_text(cand.payment_reference or "")
        cand_desc = normalize_text(cand.description or "")
        tx_ref_cmp = _comparable_ref(tx.payment_reference_normalized)
        cand_ref_cmp = _comparable_ref(cand_ref)
        merch_match = bool(tx_merch_norm and cand_merch and (tx_merch_norm == cand_merch or tx_merch_norm in cand_merch or cand_merch in tx_merch_norm))
        ref_match = bool(tx_ref_cmp and cand_ref_cmp and tx_ref_cmp == cand_ref_cmp)
        ref_distinct = bool(tx_ref_cmp and cand_ref_cmp and tx_ref_cmp != cand_ref_cmp)
        desc_distinct = bool(tx.description_normalized and cand_desc and tx.description_normalized != cand_desc)
        time_match = bool(tx.transaction_time and cand.transaction_time and tx.transaction_time == cand.transaction_time)
        time_distinct = bool(tx.transaction_time and cand.transaction_time and tx.transaction_time != cand.transaction_time)
        if merch_match:
            matched.append("merchant")
        if ref_match:
            matched.append("payment_reference")
        if time_match:
            matched.append("transaction_time")

        if cand.source_channel == tx.source_channel:
            if time_distinct and not ref_match:
                continue
            if ref_distinct and not time_match:
                continue
            if desc_distinct and not time_match and not ref_match:
                continue

        if cand.source_channel == tx.source_channel and delta == 0 and (time_match or (merch_match and ref_match) or (cand_desc and cand_desc == tx.description_normalized)):
            matches.append(DuplicateMatch(candidate_source_record_id=cand.source_record_id, candidate_source_channel=cand.source_channel, status=DuplicateStatus.EXACT_DUPLICATE, date_delta_days=delta, matched_fields=matched, missing_fields=missing, reason="Same-channel transaction matches date, amount, currency, direction, and identifying details."))
        elif cand.source_channel != tx.source_channel:
            if merch_match or ref_match or time_match:
                matches.append(DuplicateMatch(candidate_source_record_id=cand.source_record_id, candidate_source_channel=cand.source_channel, status=DuplicateStatus.POSSIBLE_CROSS_SOURCE_DUPLICATE, date_delta_days=delta, matched_fields=matched, missing_fields=missing, reason=f"Cross-source ({tx.source_channel} vs {cand.source_channel}) match within {delta}d with corroborating identifier."))
            else:
                matches.append(DuplicateMatch(candidate_source_record_id=cand.source_record_id, candidate_source_channel=cand.source_channel, status=DuplicateStatus.POSSIBLE_CROSS_SOURCE_DUPLICATE, date_delta_days=delta, matched_fields=matched, missing_fields=["merchant_or_reference"], reason=f"Cross-source ({tx.source_channel} vs {cand.source_channel}) match on amount/currency/direction within {delta}d without shared merchant/reference (do not auto-merge)."))
        else:
            matches.append(DuplicateMatch(candidate_source_record_id=cand.source_record_id, candidate_source_channel=cand.source_channel, status=DuplicateStatus.PROBABLE_DUPLICATE, date_delta_days=delta, matched_fields=matched, missing_fields=missing, reason=f"Same-channel transaction matches amount/currency/direction within {delta}d."))

    priority = {
        DuplicateStatus.EXACT_DUPLICATE: 4,
        DuplicateStatus.PROBABLE_DUPLICATE: 3,
        DuplicateStatus.POSSIBLE_CROSS_SOURCE_DUPLICATE: 2,
        DuplicateStatus.INSUFFICIENT_EVIDENCE: 1,
        DuplicateStatus.UNIQUE: 0,
    }
    if not matches:
        return DuplicateAnalysis(status=DuplicateStatus.UNIQUE, fingerprint=tx.fingerprint, compared_candidates=len(candidates), matches=[], reason=f"Compared {len(candidates)} candidate(s); no duplicates detected."), evidence

    overall = max((m.status for m in matches), key=lambda s: priority[s])
    if overall == DuplicateStatus.INSUFFICIENT_EVIDENCE and has_insufficient:
        reason = "Some duplicate candidates lacked comparable date/amount/currency fields."
    else:
        reason = f"Detected {len(matches)} potential duplicate match(es); highest severity is '{overall.value}'."
    evidence.append(EvidenceItem(stage="duplicate_analysis", signal=overall.value, detail=reason, source="duplicate_analyzer", verified=True))
    return DuplicateAnalysis(status=overall, fingerprint=tx.fingerprint, compared_candidates=len(candidates), matches=matches, reason=reason), evidence
