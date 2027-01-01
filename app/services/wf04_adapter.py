"""Stateless adapter mapping between WF-04 native dicts and the Intelligence Engine API contract.

Prototype-only helper: does NOT call n8n, modify WF-04, or mutate any ledger row.
"""
from __future__ import annotations
from typing import Any
from app.models.analysis import AnalysisResponse
from app.models.transaction import TransactionRequest
from app.policies.safety import mask_sensitive_text
from app.policies.taxonomy import map_engine_type_to_wf04_flow, map_legacy_category_proposal

def wf04_to_engine_request(wf04_tx: dict[str, Any]) -> TransactionRequest:
    """Allowlist-map a WF-04 normalized dict to TransactionRequest, stripping raw IBANs and extras."""
    raw_iban_masked = wf04_tx.get("counterparty_iban") or wf04_tx.get("counterparty_iban_masked")
    return TransactionRequest(
        source_channel=wf04_tx["source_channel"],
        source_provider=str(wf04_tx.get("source_provider") or "generic"),
        source_record_id=str(wf04_tx["source_record_id"]),
        source_message_id=wf04_tx.get("source_message_id"),
        payment_direction=wf04_tx.get("payment_direction") or "unknown",
        amount=float(wf04_tx["amount"]),
        currency=str(wf04_tx["currency"]),
        transaction_date=wf04_tx.get("transaction_date"),
        transaction_time=wf04_tx.get("transaction_time"),
        booking_date=wf04_tx.get("booking_date"),
        value_date=wf04_tx.get("value_date"),
        counterparty_name=wf04_tx.get("counterparty_name"),
        counterparty_iban_masked=mask_sensitive_text(raw_iban_masked) if raw_iban_masked else None,
        counterparty_iban_hash=wf04_tx.get("counterparty_iban_hash"),
        counterparty_bic=wf04_tx.get("counterparty_bic"),
        counterparty_bank_name=wf04_tx.get("counterparty_bank_name"),
        description=wf04_tx.get("description"),
        payment_reference=wf04_tx.get("payment_reference"),
        payment_method=wf04_tx.get("payment_method"),
        own_account_label=wf04_tx.get("own_account_label"),
        own_account_match_hint=bool(wf04_tx.get("is_own_transfer") or wf04_tx.get("own_account_match_hint")),
        is_recurring_hint=bool(wf04_tx.get("is_recurring") or wf04_tx.get("is_recurring_hint")),
    )

def engine_response_to_shadow_record(
    wf04_tx: dict[str, Any],
    response: AnalysisResponse,
) -> dict[str, Any]:
    """Build non-destructive shadow comparison preserving WF-04 5-value flow_type AND all 9 engine types."""
    legacy_cat = wf04_tx.get("final_category") or wf04_tx.get("suggested_category")
    mapped_wf04_cat, was_legacy_mapped = map_legacy_category_proposal(legacy_cat)
    engine_type = response.transaction_type.transaction_type
    mapped_flow_type = map_engine_type_to_wf04_flow(engine_type)
    return {
        "source_record_id": response.source_record_id,
        "wf04_preserved": {
            "flow_type": wf04_tx.get("flow_type"),
            "suggested_category": wf04_tx.get("suggested_category"),
            "final_category": wf04_tx.get("final_category"),
            "confidence_score": wf04_tx.get("confidence_score"),
            "review_status": wf04_tx.get("review_status"),
            "legacy_category_mapped_proposal": mapped_wf04_cat if was_legacy_mapped else None,
        },
        "engine_shadow": {
            "engine_version": response.engine_version,
            "engine_transaction_type": engine_type.value,
            "mapped_wf04_flow_type": mapped_flow_type,
            "engine_category": response.classification.category,
            "classification_status": response.classification.status.value,
            "merchant_status": response.merchant.status.value,
            "merchant_display_name": response.merchant.display_name,
            "processor_name": response.processor.processor_name,
            "duplicate_status": response.duplicate.status.value,
            "confidence_score": response.confidence.confidence_score,
            "evidence_strength": response.confidence.evidence_strength.value,
            "recommendation": response.recommendation.value,
            "warnings": response.warnings,
            "explanation": response.explanation,
        },
        "overwrites_wf04_decision": False,
        "governance": response.governance.model_dump(mode="json"),
    }
