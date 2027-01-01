"""Phase I regression tests: own-account alias privacy & conservative date parsing."""
from __future__ import annotations
import logging
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app.main import create_app
from app.models.transaction import TransactionRequest
from app.policies.taxonomy import (
    APPROVED_EXPENSE_CATEGORIES,
    Recommendation,
    TransactionType,
)
from app.repositories.knowledge_repository import InMemoryKnowledgeRepository
from app.services.normalizer import normalize_transaction
from app.services.pipeline import TransactionIntelligencePipeline

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SECRET_ALIAS = "Demo Owner"


@pytest.fixture()
def synth_repo() -> InMemoryKnowledgeRepository:
    return InMemoryKnowledgeRepository.from_json_file(FIXTURES_DIR / "synthetic_knowledge.json")


@pytest.fixture()
def synth_pipeline(synth_repo: InMemoryKnowledgeRepository) -> TransactionIntelligencePipeline:
    return TransactionIntelligencePipeline(synth_repo)


# --- Part 2: Own-account alias non-disclosure ---

def test_own_account_alias_never_exposed_in_response_or_logs(
    synth_pipeline: TransactionIntelligencePipeline,
    caplog: pytest.LogCaptureFixture,
) -> None:
    req = TransactionRequest(
        source_channel="csv_import",
        source_record_id="pi-own-1",
        payment_direction="debit",
        amount=72.00,
        currency="EUR",
        transaction_date="2026-10-19",
        booking_date="2026-10-19",
        counterparty_name=SECRET_ALIAS,
        description=f"Mastercard - ({SECRET_ALIAS} - 1234)",
        payment_reference="KREF:NOTPROVIDED",
        payment_method="sepa_transfer",
    )
    with caplog.at_level(logging.DEBUG):
        res = synth_pipeline.analyze_one(req)

    assert res.transaction_type.transaction_type == TransactionType.OWN_TRANSFER
    assert res.recommendation == Recommendation.EXCLUDE_NON_EXPENSE
    assert SECRET_ALIAS.lower() not in res.explanation.lower()
    assert SECRET_ALIAS.lower() not in res.transaction_type.reason.lower()
    assert SECRET_ALIAS.lower() not in res.normalized.description_masked.lower()
    assert all(SECRET_ALIAS.lower() not in c.lower() for c in res.merchant.candidates)
    assert all(SECRET_ALIAS.lower() not in e.detail.lower() for e in res.evidence)
    assert SECRET_ALIAS.lower() not in res.model_dump_json().lower()
    assert SECRET_ALIAS.lower() not in caplog.text.lower()
    assert "verified own-account alias" in res.explanation.lower()


def test_own_account_alias_masked_in_api_error_response(synth_repo: InMemoryKnowledgeRepository) -> None:
    app = create_app(repository=synth_repo, api_key="test-key-phase-i")

    def boom(_payload):
        raise RuntimeError(f"leaked {SECRET_ALIAS}")

    app.state.pipeline.analyze_one = boom
    client = TestClient(app, raise_server_exceptions=False)
    r500 = client.post(
        "/v1/analyze",
        headers={"X-API-Key": "test-key-phase-i"},
        json={
            "source_channel": "csv_import", "source_record_id": "pi-err-1",
            "payment_direction": "debit", "amount": 10.0, "currency": "EUR",
            "booking_date": "2026-10-19", "counterparty_name": SECRET_ALIAS,
        },
    )
    assert r500.status_code == 500
    assert SECRET_ALIAS.lower() not in r500.text.lower()


def test_own_account_http_exception_masks_alias(synth_repo: InMemoryKnowledgeRepository) -> None:
    from fastapi import HTTPException
    app = create_app(repository=synth_repo, api_key="test-key-phase-i")

    def boom(_payload):
        raise HTTPException(status_code=400, detail=f"Invalid alias {SECRET_ALIAS}")

    app.state.pipeline.analyze_one = boom
    client = TestClient(app, raise_server_exceptions=False)
    r400 = client.post(
        "/v1/analyze",
        headers={"X-API-Key": "test-key-phase-i"},
        json={
            "source_channel": "csv_import", "source_record_id": "pi-err-2",
            "payment_direction": "debit", "amount": 10.0, "currency": "EUR",
            "booking_date": "2026-10-19", "counterparty_name": "FreshMart",
        },
    )
    assert r400.status_code == 400
    assert SECRET_ALIAS.lower() not in r400.text.lower()


def test_reversal_precedence_preserved_with_own_account_policy(synth_pipeline: TransactionIntelligencePipeline) -> None:
    req = TransactionRequest(
        source_channel="csv_import",
        source_record_id="pi-rev-1",
        payment_direction="credit",
        amount=100.00,
        currency="EUR",
        booking_date="2026-10-19",
        counterparty_name="Bank",
        description="Storno Rueckbuchung",
        payment_method="sepa_transfer",
    )
    res = synth_pipeline.analyze_one(req)
    assert res.transaction_type.transaction_type == TransactionType.REVERSAL
    assert res.recommendation == Recommendation.EXCLUDE_NON_EXPENSE


# --- Part 3: Yearless short timestamp DD.MM HH.MM ---

def test_yearless_short_timestamp_valid_same_year() -> None:
    nt = normalize_transaction(TransactionRequest(
        source_channel="csv_import", source_record_id="pi-dt-175",
        payment_direction="debit", amount=13.99, currency="EUR",
        booking_date="2026-08-04", value_date="2026-08-04",
        counterparty_name="MEDIA MARKT SAGT DANKE.",
        description="MEDIA MARKT SAGT DANKE. 100000000000000000000000001 ELV12345678 31.07 13.11 Der Einzug erfolgt",
        payment_method="direct_debit",
    ))
    assert nt.transaction_date == "2026-07-31"
    assert nt.transaction_time == "13:11:00"
    assert nt.effective_date == "2026-07-31"
    assert nt.booking_date == "2026-08-04"
    assert nt.value_date == "2026-08-04"
    assert nt.date_source == "embedded_description_datetime"


def test_yearless_short_timestamp_year_boundary() -> None:
    nt = normalize_transaction(TransactionRequest(
        source_channel="csv_import", source_record_id="pi-dt-yb",
        payment_direction="debit", amount=25.00, currency="EUR",
        booking_date="2027-01-03", value_date="2027-01-03",
        description="ELV123456 31.12 22.15 Merchant",
        payment_method="direct_debit",
    ))
    assert nt.transaction_date == "2026-12-31"
    assert nt.transaction_time == "22:15:00"
    assert nt.booking_date == "2027-01-03"


def test_yearless_short_timestamp_leap_year_valid_and_invalid() -> None:
    ok = normalize_transaction(TransactionRequest(
        source_channel="csv_import", source_record_id="pi-dt-leap-ok",
        payment_direction="debit", amount=10.0, currency="EUR",
        booking_date="2024-03-02",
        description="ELV 29.02 10.30 Shop",
        payment_method="direct_debit",
    ))
    assert ok.transaction_date == "2024-02-29"
    assert ok.transaction_time == "10:30:00"

    bad = normalize_transaction(TransactionRequest(
        source_channel="csv_import", source_record_id="pi-dt-leap-bad",
        payment_direction="debit", amount=10.0, currency="EUR",
        booking_date="2026-03-02",
        description="ELV 29.02 10.30 Shop",
        payment_method="direct_debit",
    ))
    assert bad.transaction_date is None
    assert bad.transaction_time is None
    assert bad.effective_date == "2026-03-02"
    assert bad.date_source == "booking_date_fallback"


@pytest.mark.parametrize(
    "desc,booking_date",
    [
        ("ELV 31.04 12.00 Shop", "2026-05-02"),   # invalid calendar day
        ("ELV 31.07 24.00 Shop", "2026-08-04"),   # invalid hour
        ("ELV 31.07 12.60 Shop", "2026-08-04"),   # invalid minute
        ("ELV 15.09 10.00 Shop", "2026-08-04"),   # future vs booking_date
        ("ELV 01.06 10.00 Shop", "2026-08-04"),   # stale >30 days
    ],
)
def test_yearless_short_timestamp_rejects_invalid_and_ambiguous(desc: str, booking_date: str) -> None:
    nt = normalize_transaction(TransactionRequest(
        source_channel="csv_import", source_record_id="pi-dt-bad",
        payment_direction="debit", amount=10.0, currency="EUR",
        booking_date=booking_date, description=desc, payment_method="direct_debit",
    ))
    assert nt.transaction_date is None
    assert nt.transaction_time is None
    assert nt.effective_date == booking_date
    assert nt.date_source == "booking_date_fallback"


def test_yearless_short_timestamp_without_anchor_date_rejected() -> None:
    nt = normalize_transaction(TransactionRequest(
        source_channel="csv_import", source_record_id="pi-dt-noanchor",
        payment_direction="debit", amount=13.99, currency="EUR",
        description="ELV12345678 31.07 13.11 Merchant",
        payment_method="direct_debit",
    ))
    assert nt.transaction_date is None
    assert nt.transaction_time is None
    assert nt.effective_date is None
    assert any(w.startswith("MISSING_DATE") for w in nt.warnings)


def test_yearless_short_timestamp_emits_discrepancy_against_stale_tx_date() -> None:
    nt = normalize_transaction(TransactionRequest(
        source_channel="csv_import", source_record_id="pi-dt-disc",
        payment_direction="debit", amount=13.99, currency="EUR",
        transaction_date="2026-08-04", booking_date="2026-08-04",
        description="ELV12345678 31.07 13.11 Merchant",
        payment_method="direct_debit",
    ))
    assert any(w.startswith("DATE_DISCREPANCY") and "2026-07-31" in w for w in nt.warnings)


# --- Part 3: Bluecode/PAYONE timestamp DD.MM.YYYY HH MM ---

def test_bluecode_space_timestamp_precedence_over_booking_date() -> None:
    nt = normalize_transaction(TransactionRequest(
        source_channel="csv_import", source_record_id="pi-bc-ok",
        payment_direction="debit", amount=9.88, currency="EUR",
        booking_date="2026-10-07", value_date="2026-10-07",
        counterparty_name="PAYONE GmbH",
        description="SampleMart dankt fuer deinen Einkauf Bluecode ID TEST12 05.10.2026 17 13 POS 1001",
        payment_method="direct_debit",
    ))
    assert nt.transaction_date == "2026-10-05"
    assert nt.transaction_time == "17:13:00"
    assert nt.effective_date == "2026-10-05"
    assert nt.booking_date == "2026-10-07"
    assert nt.date_source == "embedded_description_datetime"


def test_bluecode_space_timestamp_invalid_and_missing_time() -> None:
    bad_day = normalize_transaction(TransactionRequest(
        source_channel="csv_import", source_record_id="pi-bc-badday",
        payment_direction="debit", amount=9.88, currency="EUR",
        booking_date="2026-10-07",
        description="Bluecode ID TEST12 32.10.2026 17 13 POS 1001",
        payment_method="direct_debit",
    ))
    assert bad_day.transaction_date is None
    assert bad_day.transaction_time is None

    bad_time = normalize_transaction(TransactionRequest(
        source_channel="csv_import", source_record_id="pi-bc-badtime",
        payment_direction="debit", amount=9.88, currency="EUR",
        booking_date="2026-10-07",
        description="Bluecode ID TEST12 05.10.2026 25 13 POS 1001",
        payment_method="direct_debit",
    ))
    assert bad_time.transaction_date is None
    assert bad_time.transaction_time is None

    date_only = normalize_transaction(TransactionRequest(
        source_channel="csv_import", source_record_id="pi-bc-dateonly",
        payment_direction="debit", amount=9.88, currency="EUR",
        booking_date="2026-10-07",
        description="Bluecode ID TEST12 05.10.2026 POS 1001",
        payment_method="direct_debit",
    ))
    assert date_only.transaction_time is None
    assert date_only.effective_date == "2026-10-07"


def test_full_year_timestamp_takes_priority_over_yearless_fragment() -> None:
    nt = normalize_transaction(TransactionRequest(
        source_channel="csv_import", source_record_id="pi-dt-prio",
        payment_direction="debit", amount=15.0, currency="EUR",
        booking_date="2026-10-07",
        description="Ref 01.10 09.00 Bluecode 05.10.2026 17 13 POS",
        payment_method="direct_debit",
    ))
    assert nt.transaction_date == "2026-10-05"
    assert nt.transaction_time == "17:13:00"


def test_canonical_15_taxonomy_unchanged() -> None:
    assert len(APPROVED_EXPENSE_CATEGORIES) == 15
