"""Merchant and payment-processor resolver keeping processor identity strictly separate."""
from __future__ import annotations
import re
from app.models.analysis import EvidenceItem, MerchantResolution, ProcessorResolution
from app.models.transaction import NormalizedTransaction
from app.policies.taxonomy import MerchantResolutionStatus
from app.repositories.knowledge_repository import KnowledgeRepository
from app.services.normalizer import normalize_text

_GENERIC_SETTLEMENT_RE = re.compile(
    r"^(abrechnung\s+karte|kartenzahlung|lastschrift|sepa-?lastschrift|deutsche\s+bank(\s+ag)?|db\s+infoservices.*|umsatz|buchung|ueberweisung|unknown|n/?a)$",
    re.IGNORECASE,
)

def _clean_candidate(raw: str) -> str:
    s = re.sub(r"\s+GIR\s+\d+$", "", raw.strip(), flags=re.IGNORECASE)
    s = re.sub(r"^(?:paypal|sumup|stripe|adyen|klarna|mollie)\s*[.*\s]+", "", s, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", s).strip(" .-/")

def resolve_processor_and_merchant(tx: NormalizedTransaction, repo: KnowledgeRepository) -> tuple[ProcessorResolution, MerchantResolution, list[EvidenceItem]]:
    evidence: list[EvidenceItem] = []
    combined_norm = normalize_text(" ".join(p for p in (tx.counterparty_raw_masked or "", tx.description_masked, tx.payment_reference_masked) if p))
    processor = ProcessorResolution(detected=False)
    matched_proc_rel = None
    for rel in repo.get_processor_relationships():
        if any(re.search(pat, combined_norm, re.IGNORECASE) for pat in rel.descriptor_patterns):
            matched_proc_rel = rel
            processor = ProcessorResolution(
                detected=True, processor_id=rel.processor_id, processor_name=rel.processor_name,
                is_collection_agency=rel.is_collection_agency, is_remittance_service=rel.is_remittance_service,
                evidence_note=f"Matched verified processor relationship '{rel.processor_id}' ({rel.processor_name}).",
            )
            evidence.append(EvidenceItem(
                stage="processor_resolution", signal="processor_detected",
                detail=f"Detected intermediary '{rel.processor_name}' separately from underlying merchant.",
                source=f"knowledge:{rel.processor_id}", verified=True,
            ))
            break
    cp_is_generic = not tx.counterparty_normalized or bool(_GENERIC_SETTLEMENT_RE.match(tx.counterparty_normalized))
    cp_is_processor = bool(matched_proc_rel and tx.counterparty_normalized and any(re.search(pat, tx.counterparty_normalized, re.IGNORECASE) for pat in matched_proc_rel.descriptor_patterns))
    extracted_candidate = ""
    extraction_method = None
    if matched_proc_rel:
        for pat in matched_proc_rel.extraction_patterns:
            for src in (tx.description_masked, tx.payment_reference_masked):
                if not src:
                    continue
                m = re.search(pat, src, re.IGNORECASE)
                if m and m.group(1):
                    cand = _clean_candidate(m.group(1))
                    if len(cand) >= 2 and not _GENERIC_SETTLEMENT_RE.match(normalize_text(cand)):
                        extracted_candidate = cand
                        extraction_method = f"processor_extract:{matched_proc_rel.processor_id}"
                        break
            if extracted_candidate:
                break
    if not extracted_candidate and "//" in tx.description_masked:
        cand = _clean_candidate(tx.description_masked.split("//", 1)[0])
        cand_norm = normalize_text(cand)
        is_proc_only = bool(matched_proc_rel and any(re.search(p, cand_norm, re.IGNORECASE) for p in matched_proc_rel.descriptor_patterns))
        if len(cand_norm) >= 2 and not _GENERIC_SETTLEMENT_RE.match(cand_norm) and not is_proc_only:
            extracted_candidate = cand
            extraction_method = "card_slash_prefix"
    if not extracted_candidate and not cp_is_generic and not cp_is_processor and tx.counterparty_raw_masked:
        extracted_candidate = tx.counterparty_raw_masked.strip()
        extraction_method = "counterparty_field"
    if matched_proc_rel and not extracted_candidate:
        evidence.append(EvidenceItem(stage="merchant_resolution", signal="processor_without_merchant", detail=f"Processor '{matched_proc_rel.processor_name}' detected, but no underlying merchant could be extracted.", source="merchant_resolver", verified=True))
        return processor, MerchantResolution(status=MerchantResolutionStatus.UNRESOLVED, resolution_method="processor_only_no_underlying_merchant", candidates=[], is_generic_settlement_label=cp_is_generic), evidence
    if not extracted_candidate:
        evidence.append(EvidenceItem(stage="merchant_resolution", signal="missing_or_generic_merchant", detail="No reliable merchant descriptor present (missing or generic settlement label).", source="merchant_resolver", verified=True))
        return processor, MerchantResolution(status=MerchantResolutionStatus.UNRESOLVED, resolution_method="no_merchant_descriptor", candidates=[], is_generic_settlement_label=cp_is_generic), evidence
    cand_norm = normalize_text(extracted_candidate)
    matched_merchants: dict[str, tuple[str, str, str]] = {}
    for alias in repo.get_merchant_aliases():
        pat_norm = normalize_text(alias.alias_pattern)
        hit = (cand_norm == pat_norm) if alias.match_type == "exact" else ((pat_norm != "" and pat_norm in cand_norm) if alias.match_type == "contains" else bool(re.search(alias.alias_pattern, cand_norm, re.IGNORECASE)))
        if hit:
            kind = "exact" if cand_norm == normalize_text(alias.canonical_name) else alias.match_type
            matched_merchants[alias.canonical_merchant_id] = (alias.canonical_name, alias.alias_id, kind)
    if len(matched_merchants) > 1:
        names = sorted(v[0] for v in matched_merchants.values())
        evidence.append(EvidenceItem(stage="merchant_resolution", signal="ambiguous_merchant_matches", detail=f"Descriptor '{extracted_candidate}' matched multiple verified merchants: {', '.join(names)}.", source="knowledge_repository", verified=True))
        return processor, MerchantResolution(status=MerchantResolutionStatus.AMBIGUOUS, resolution_method=extraction_method, candidates=names, is_generic_settlement_label=cp_is_generic), evidence
    if len(matched_merchants) == 1:
        canon_id, (canon_name, alias_id, kind) = next(iter(matched_merchants.items()))
        status = MerchantResolutionStatus.RESOLVED_VIA_PROCESSOR if processor.detected else (MerchantResolutionStatus.RESOLVED_EXACT if kind == "exact" else MerchantResolutionStatus.RESOLVED_ALIAS)
        evidence.append(EvidenceItem(stage="merchant_resolution", signal=status.value, detail=f"Resolved '{extracted_candidate}' -> '{canon_name}' via verified alias '{alias_id}'.", source=f"knowledge:{alias_id}", verified=True))
        return processor, MerchantResolution(status=status, canonical_merchant_id=canon_id, display_name=canon_name, normalized_name=normalize_text(canon_name), resolution_method=extraction_method, candidates=[canon_name], is_generic_settlement_label=cp_is_generic), evidence
    own_aliases = [normalize_text(a) for a in repo.get_own_account_aliases() if a and a.strip()]
    if any(oa and (cand_norm == oa or oa in cand_norm) for oa in own_aliases):
        evidence.append(EvidenceItem(stage="merchant_resolution", signal="own_account_alias_suppressed", detail="Extracted descriptor matches a verified own-account alias (suppressed for privacy).", source="merchant_resolver", verified=True))
        return processor, MerchantResolution(status=MerchantResolutionStatus.UNRESOLVED, resolution_method="own_account_alias", candidates=[], is_generic_settlement_label=cp_is_generic), evidence
    evidence.append(EvidenceItem(stage="merchant_resolution", signal="merchant_unresolved", detail=f"Extracted descriptor '{extracted_candidate}' has no verified merchant mapping.", source="merchant_resolver", verified=True))
    return processor, MerchantResolution(status=MerchantResolutionStatus.UNRESOLVED, resolution_method=extraction_method, candidates=[extracted_candidate], is_generic_settlement_label=cp_is_generic), evidence
