"""Pydantic v2 models for inbound transaction analysis requests."""
from __future__ import annotations
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field

PaymentDirection = Literal["debit", "credit", "unknown"]
SourceChannel = Literal["csv_import", "gmail", "manual", "api", "other"]

class DuplicateCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_record_id: str = Field(..., min_length=1, max_length=200)
    source_channel: SourceChannel = "other"
    source_message_id: str | None = Field(default=None, max_length=200)
    payment_direction: PaymentDirection = "unknown"
    amount: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    currency: str | None = Field(default=None, min_length=3, max_length=3, pattern=r"^[A-Za-z]{3}$")
    transaction_date: str | None = None
    transaction_time: str | None = None
    booking_date: str | None = None
    counterparty_name: str | None = Field(default=None, max_length=200)
    merchant_hint: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=1000)
    payment_reference: str | None = Field(default=None, max_length=500)

class TransactionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: str = Field(default="1.0.0", max_length=20)
    source_channel: SourceChannel
    source_provider: str = Field(default="generic", min_length=1, max_length=100)
    source_record_id: str = Field(..., min_length=1, max_length=200)
    source_message_id: str | None = Field(default=None, max_length=200)
    payment_direction: PaymentDirection
    amount: float = Field(..., gt=0, allow_inf_nan=False)
    currency: str = Field(..., min_length=3, max_length=3, pattern=r"^[A-Za-z]{3}$")
    transaction_date: str | None = None
    transaction_time: str | None = None
    booking_date: str | None = None
    value_date: str | None = None
    counterparty_name: str | None = Field(default=None, max_length=200)
    counterparty_iban_masked: str | None = Field(default=None, max_length=40)
    counterparty_iban_hash: str | None = Field(default=None, max_length=128)
    counterparty_bic: str | None = Field(default=None, max_length=20)
    counterparty_bank_name: str | None = Field(default=None, max_length=160)
    description: str | None = Field(default=None, max_length=2000)
    payment_reference: str | None = Field(default=None, max_length=1000)
    payment_method: str | None = Field(default=None, max_length=60)
    own_account_label: str | None = Field(default=None, max_length=120)
    own_account_match_hint: bool = False
    is_recurring_hint: bool = False
    candidate_transactions: list[DuplicateCandidate] = Field(default_factory=list, max_length=500)
    metadata: dict[str, Any] = Field(default_factory=dict)

class BatchAnalyzeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: str = Field(default="1.0.0", max_length=20)
    transactions: list[TransactionRequest] = Field(..., min_length=1, max_length=500)
    check_intra_batch_duplicates: bool = True

class NormalizedTransaction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_channel: SourceChannel
    source_provider: str
    source_record_id: str
    source_message_id: str | None = None
    payment_direction: PaymentDirection
    amount: float
    currency: str
    transaction_date: str | None = None
    transaction_time: str | None = None
    booking_date: str | None = None
    value_date: str | None = None
    effective_date: str | None = None
    date_source: str = "missing"
    embedded_timestamp_found: bool = False
    counterparty_raw_masked: str | None = None
    counterparty_normalized: str = ""
    counterparty_iban_masked: str | None = None
    counterparty_iban_hash: str | None = None
    counterparty_bic: str | None = None
    counterparty_bank_name: str | None = None
    description_masked: str = ""
    description_normalized: str = ""
    payment_reference_masked: str = ""
    payment_reference_normalized: str = ""
    payment_method: str = "unknown"
    own_account_label: str | None = None
    own_account_match_hint: bool = False
    is_recurring_hint: bool = False
    fingerprint: str = ""
    warnings: list[str] = Field(default_factory=list)
