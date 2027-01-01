"""Isolated knowledge models — strictly separate from production Data Tables."""
from __future__ import annotations
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from app.policies.taxonomy import TransactionType

class MerchantAlias(BaseModel):
    model_config = ConfigDict(extra="forbid")
    alias_id: str
    canonical_merchant_id: str
    canonical_name: str
    alias_pattern: str
    match_type: Literal["exact", "contains", "regex"] = "contains"
    verified: bool = True
    source: str = "fixture"

class MerchantCategoryMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mapping_id: str
    canonical_merchant_id: str
    canonical_name: str
    category: str
    default_purpose: str | None = None
    verified: bool = True
    source: str = "fixture"

class TransactionTypeMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mapping_id: str
    name: str
    pattern: str
    match_type: Literal["contains", "regex"] = "regex"
    direction_filter: Literal["debit", "credit", "any"] = "any"
    transaction_type: TransactionType
    default_purpose: str | None = None
    priority: int = 50
    verified: bool = True
    source: str = "fixture"

class ProcessorRelationship(BaseModel):
    model_config = ConfigDict(extra="forbid")
    processor_id: str
    processor_name: str
    descriptor_patterns: list[str]
    extraction_patterns: list[str] = Field(default_factory=list)
    is_collection_agency: bool = False
    is_remittance_service: bool = False
    verified: bool = True
    source: str = "fixture"

class UnverifiedAISuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    suggestion_id: str
    merchant_key: str
    suggested_merchant_name: str | None = None
    suggested_category: str | None = None
    suggested_transaction_type: TransactionType | None = None
    rationale: str = ""
    provider: str = "external_ai_unverified"
    verified: Literal[False] = False
    promoted: Literal[False] = False
