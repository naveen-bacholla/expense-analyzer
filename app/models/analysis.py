"""Pydantic v2 response models for transaction analysis results."""
from __future__ import annotations
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from app.policies.taxonomy import (
    ClassificationStatus, DuplicateStatus, EvidenceStrength,
    MerchantResolutionStatus, Recommendation, TransactionType,
)

class EvidenceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stage: str
    signal: str
    detail: str
    source: str
    verified: bool = True

class ProcessorResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    detected: bool = False
    processor_id: str | None = None
    processor_name: str | None = None
    is_collection_agency: bool = False
    is_remittance_service: bool = False
    evidence_note: str | None = None

class MerchantResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: MerchantResolutionStatus
    canonical_merchant_id: str | None = None
    display_name: str | None = None
    normalized_name: str | None = None
    resolution_method: str | None = None
    candidates: list[str] = Field(default_factory=list)
    is_generic_settlement_label: bool = False

class TransactionTypeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    transaction_type: TransactionType
    rule_id: str | None = None
    reason: str
    conflicting_signals: list[str] = Field(default_factory=list)

class CategoryResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: ClassificationStatus
    category: str | None = None
    purpose_hint: str | None = None
    mapping_id: str | None = None
    rejected_candidate_category: str | None = None
    reason: str

class DuplicateMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate_source_record_id: str
    candidate_source_channel: str
    status: DuplicateStatus
    date_delta_days: int | None = None
    matched_fields: list[str] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    reason: str

class DuplicateAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: DuplicateStatus
    fingerprint: str
    compared_candidates: int = 0
    matches: list[DuplicateMatch] = Field(default_factory=list)
    reason: str

class ConfidenceAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confidence_score: float | None = Field(default=None, ge=0.0, le=1.0)
    is_calibrated: bool = False
    evidence_strength: EvidenceStrength
    notes: list[str] = Field(default_factory=list)

class UnverifiedSuggestionNote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suggestion_id: str
    provider: str
    suggested_merchant_name: str | None = None
    suggested_category: str | None = None
    suggested_transaction_type: TransactionType | None = None
    rationale: str = ""
    used_for_decision: Literal[False] = False

class GovernanceInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    writes_to_ledger: bool = False
    sends_telegram: bool = False
    auto_promotes_knowledge: bool = False
    uses_external_ai: bool = False
    final_decision_authority: str = "n8n"

class NormalizedSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_channel: str
    source_provider: str
    source_record_id: str
    payment_direction: str
    amount: float
    currency: str
    transaction_date: str | None = None
    transaction_time: str | None = None
    booking_date: str | None = None
    value_date: str | None = None
    effective_date: str | None = None
    date_source: str
    payment_method: str
    counterparty_iban_masked: str | None = None
    description_masked: str

class AnalysisResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: str = "1.0.0"
    engine_version: str = "0.1.0"
    source_record_id: str
    normalized: NormalizedSummary
    processor: ProcessorResolution
    merchant: MerchantResolution
    transaction_type: TransactionTypeResult
    classification: CategoryResult
    duplicate: DuplicateAnalysis
    confidence: ConfidenceAssessment
    recommendation: Recommendation
    explanation: str
    evidence: list[EvidenceItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    unverified_suggestions: list[UnverifiedSuggestionNote] = Field(default_factory=list)
    governance: GovernanceInfo = Field(default_factory=GovernanceInfo)

class BatchAnalysisResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: str = "1.0.0"
    engine_version: str = "0.1.0"
    total_received: int
    total_analyzed: int
    summary_by_recommendation: dict[str, int]
    summary_by_transaction_type: dict[str, int]
    summary_by_duplicate_status: dict[str, int]
    results: list[AnalysisResponse]
    governance: GovernanceInfo = Field(default_factory=GovernanceInfo)
