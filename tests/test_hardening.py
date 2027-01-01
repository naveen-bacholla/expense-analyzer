"""All 8 mandatory hardening test groups plus legacy mapping proposals."""
from __future__ import annotations
import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, ValidationError as JsonSchemaValidationError
from pydantic import ValidationError
from app.main import create_app
from app.models.transaction import TransactionRequest
from app.policies.taxonomy import (
    ENGINE_TYPE_TO_WF04_FLOW_TYPE,
    EvidenceStrength,
    LEGACY_CATEGORY_MAPPING_PROPOSALS,
    Recommendation,
    TransactionType,
    map_legacy_category_proposal,
)
from app.repositories.knowledge_repository import InMemoryKnowledgeRepository
from app.services.pipeline import TransactionIntelligencePipeline
from app.services.wf04_adapter import engine_response_to_shadow_record, wf04_to_engine_request

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SCHEMAS_DIR = Path(__file__).resolve().parent.parent / "schemas"
TEST_KEY = "synth-hardening-api-key"

@pytest.fixture()
def pipeline() -> TransactionIntelligencePipeline:
    repo = InMemoryKnowledgeRepository.from_json_file(FIXTURES_DIR / "synthetic_knowledge.json")
    return TransactionIntelligencePipeline(repo)

# Group 1: Literal underscore payment_method inputs without keyword fallback in description
@pytest.mark.parametrize("pm", ["bank_booking", "direct_debit", "sepa_transfer", "atm_cash"])
def test_group1_underscore_payment_methods_preserved(pipeline: TransactionIntelligencePipeline, pm: str) -> None:
    res = pipeline.analyze_one(TransactionRequest(
        source_channel="gmail" if pm == "bank_booking" else "csv_import",
        source_record_id=f"pm-{pm}",
        payment_direction="debit",
        amount=15.00,
        currency="EUR",
        transaction_date="2026-12-20",
        description="Opaque neutral entry 123",
        payment_method=pm,
    ))
    assert res.normalized.payment_method == pm
    if pm == "bank_booking":
        assert res.transaction_type.transaction_type == TransactionType.UNKNOWN
        assert res.recommendation == Recommendation.REQUEST_CLARIFICATION

# Group 2: inf / -inf / NaN, numeric currency, and malformed time validation
def test_group2_numeric_and_currency_and_time_validation(pipeline: TransactionIntelligencePipeline) -> None:
    for bad_amt in (float("inf"), float("-inf"), float("nan"), 0.0, -1.0):
        with pytest.raises(ValidationError):
            TransactionRequest(source_channel="csv_import", source_record_id="bad-a", payment_direction="debit", amount=bad_amt, currency="EUR")
    for bad_cur in ("123", "E1R", "EURO", "EU"):
        with pytest.raises(ValidationError):
            TransactionRequest(source_channel="csv_import", source_record_id="bad-c", payment_direction="debit", amount=10.0, currency=bad_cur)
    res = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="bad-t", payment_direction="debit",
        amount=10.0, currency="EUR", booking_date="2026-12-10", transaction_time="25:99:99",
    ))
    assert res.normalized.transaction_time is None
    assert any("MALFORMED_TIME" in w for w in res.warnings)

# Group 3: Unmasked IBAN inside counterparty_iban_masked emits warning and masks output
def test_group3_unmasked_iban_in_masked_field_warns_and_masks(pipeline: TransactionIntelligencePipeline) -> None:
    res = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="iban-warn-1",
        payment_direction="debit", amount=12.00, currency="EUR", booking_date="2026-12-10",
        counterparty_name="FreshMart", counterparty_iban_masked="DE89370400440532013000",
        description="FreshMart", payment_method="card",
    ))
    assert any("SENSITIVE_INPUT_MASKED" in w and "counterparty_iban_masked" in w for w in res.warnings)
    assert "DE89370400440532013000" not in res.model_dump_json()

# Group 4: Rent / utility payments to individuals are NOT excluded as third_party_transfer
def test_group4_rent_and_utility_sepa_to_person_protected(pipeline: TransactionIntelligencePipeline) -> None:
    strong_rent = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="rent-strong",
        payment_direction="debit", amount=600.00, currency="EUR", booking_date="2026-12-10",
        counterparty_name="Max Example", description="room rent + water bill", payment_method="sepa_transfer",
    ))
    assert strong_rent.transaction_type.transaction_type == TransactionType.EXPENSE
    assert strong_rent.recommendation != Recommendation.EXCLUDE_NON_EXPENSE
    assert strong_rent.recommendation == Recommendation.REQUEST_CLARIFICATION

    miete_de = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="rent-miete",
        payment_direction="debit", amount=480.00, currency="EUR", booking_date="2026-12-10",
        counterparty_name="Anna Beispiel", description="Nebenkosten und Miete Dezember", payment_method="sepa_transfer",
    ))
    assert miete_de.transaction_type.transaction_type == TransactionType.EXPENSE
    assert miete_de.recommendation != Recommendation.EXCLUDE_NON_EXPENSE

    weak_bill = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="rent-weak",
        payment_direction="debit", amount=150.00, currency="EUR", booking_date="2026-12-10",
        counterparty_name="Max Example", description="deposit", payment_method="sepa_transfer",
    ))
    assert weak_bill.transaction_type.transaction_type == TransactionType.UNKNOWN
    assert weak_bill.recommendation == Recommendation.REQUEST_CLARIFICATION

    pure_split = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="p2p-pure",
        payment_direction="debit", amount=25.00, currency="EUR", booking_date="2026-12-10",
        counterparty_name="Max Example", description="dinner split", payment_method="sepa_transfer",
    ))
    assert pure_split.transaction_type.transaction_type == TransactionType.THIRD_PARTY_TRANSFER
    assert pure_split.recommendation == Recommendation.EXCLUDE_NON_EXPENSE

# Group 5: Missing date + insufficient duplicate evidence downgrades strength & blocks accept_suggestion
def test_group5_missing_date_blocks_strong_and_accept_suggestion(pipeline: TransactionIntelligencePipeline) -> None:
    fee = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="fee-nodate",
        payment_direction="debit", amount=9.90, currency="EUR",
        description="Kontoführung Q4", payment_method="unknown",
    ))
    assert fee.transaction_type.transaction_type == TransactionType.BANK_FEE
    assert fee.confidence.evidence_strength != EvidenceStrength.STRONG
    assert fee.recommendation == Recommendation.REQUEST_CLARIFICATION
    assert any("MISSING_DATE" in w for w in fee.warnings)

    inc = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="inc-nodate",
        payment_direction="credit", amount=2000.00, currency="EUR",
        counterparty_name="Employer GmbH", description="Gehalt", payment_method="sepa_transfer",
    ))
    assert inc.confidence.evidence_strength != EvidenceStrength.STRONG
    assert inc.recommendation == Recommendation.REQUEST_CLARIFICATION

# Group 6: Embedded description timestamp differing from supplied transaction_date warns DATE_DISCREPANCY
def test_group6_date_discrepancy_warning_and_downgrade(pipeline: TransactionIntelligencePipeline) -> None:
    res = pipeline.analyze_one(TransactionRequest(
        source_channel="csv_import", source_record_id="dt-diff",
        payment_direction="debit", amount=15.00, currency="EUR",
        transaction_date="2026-12-15", booking_date="2026-12-15",
        counterparty_name="FreshMart", description="FreshMart//City/DE 12-12-2026T18:30:00",
        payment_method="card",
    ))
    assert res.normalized.transaction_date == "2026-12-15"
    assert res.normalized.transaction_time is None
    assert any("DATE_DISCREPANCY" in w for w in res.warnings)
    assert res.confidence.evidence_strength == EvidenceStrength.MODERATE
    assert res.recommendation != Recommendation.ACCEPT_SUGGESTION

# Group 7: WF-04 adapter round-trip contract + 9->5 flow_type + legacy category proposals
def test_group7_wf04_adapter_contract_and_legacy_mappings(pipeline: TransactionIntelligencePipeline) -> None:
    # Verify all 4 explicit legacy proposals
    assert LEGACY_CATEGORY_MAPPING_PROPOSALS == {
        "Fitness": "Health",
        "Dining": "Dining & Coffee",
        "Internet / Utilities": "Utilities",
        "Mobile / Telecom": "Utilities",
    }
    assert map_legacy_category_proposal("Fitness") == ("Health", True)
    assert map_legacy_category_proposal("Dining") == ("Dining & Coffee", True)
    assert map_legacy_category_proposal("Internet / Utilities") == ("Utilities", True)
    assert map_legacy_category_proposal("Mobile / Telecom") == ("Utilities", True)
    assert map_legacy_category_proposal("Groceries") == ("Groceries", False)
    assert map_legacy_category_proposal("InventedThing") == (None, False)

    # Verify all 9 engine transaction types map cleanly to WF-04's 5 flow_type values
    allowed_wf04_flows = {"expense", "income", "refund", "own_transfer", "unknown"}
    assert set(ENGINE_TYPE_TO_WF04_FLOW_TYPE.keys()) == set(TransactionType)
    assert set(ENGINE_TYPE_TO_WF04_FLOW_TYPE.values()).issubset(allowed_wf04_flows)

    wf04_native = {
        "source_channel": "csv_import",
        "source_provider": "deutsche_bank_de",
        "source_record_id": "db_csv:synth:1",
        "payment_direction": "debit",
        "flow_type": "expense",
        "amount": 44.99,
        "currency": "EUR",
        "amount_base": 44.99,
        "transaction_date": "2026-12-15",
        "transaction_time": None,
        "booking_date": "2026-12-15",
        "value_date": "2026-12-15",
        "counterparty_name": "Finion Capital GmbH",
        "counterparty_iban_raw": "DE89370400440532013000",
        "counterparty_iban": "DE89 **** **** 3000",
        "counterparty_iban_hash": "a" * 64,
        "is_psp_intermediary": True,
        "description": "Einzug fuer FitClub Sample/Monthly fee",
        "payment_method": "direct_debit",
        "suggested_category": "Fitness",
        "final_category": "Fitness",
        "confidence_score": 85,
        "review_status": "auto_categorized",
        "raw_metadata": {"file_name": "synthetic.csv"},
    }
    req = wf04_to_engine_request(wf04_native)
    assert "DE89370400440532013000" not in req.model_dump_json()
    res = pipeline.analyze_one(req)
    shadow = engine_response_to_shadow_record(wf04_native, res)
    assert shadow["overwrites_wf04_decision"] is False
    assert shadow["wf04_preserved"]["final_category"] == "Fitness"
    assert shadow["wf04_preserved"]["legacy_category_mapped_proposal"] == "Health"
    assert shadow["engine_shadow"]["engine_category"] == "Health"
    assert shadow["engine_shadow"]["engine_transaction_type"] == "expense"
    assert shadow["engine_shadow"]["mapped_wf04_flow_type"] == "expense"
    assert wf04_native["final_category"] == "Fitness"

# Group 8: X-API-Key auth (503/401/403/200), batch >500 422, structured errors, and strict 16-field required schema
def test_group8_api_auth_batch_limit_errors_and_strict_required_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = InMemoryKnowledgeRepository.from_json_file(FIXTURES_DIR / "synthetic_knowledge.json")
    valid_payload = {
        "source_channel": "csv_import", "source_record_id": "auth-1",
        "payment_direction": "debit", "amount": 10.0, "currency": "EUR",
        "booking_date": "2026-12-10", "counterparty_name": "FreshMart", "payment_method": "card",
    }

    # Unconfigured API key -> fail-closed 503
    monkeypatch.delenv("ENGINE_API_KEY", raising=False)
    c_nokey = TestClient(create_app(repository=repo, api_key=None))
    assert c_nokey.get("/health").status_code == 200
    r503 = c_nokey.post("/v1/analyze", json=valid_payload)
    assert r503.status_code == 503
    assert r503.json()["error"] == "http_error"

    # Configured API key -> 401 missing, 403 invalid, 200 valid
    client = TestClient(create_app(repository=repo, api_key=TEST_KEY))
    assert client.post("/v1/analyze", json=valid_payload).status_code == 401
    assert client.post("/v1/analyze", headers={"X-API-Key": "wrong-key"}, json=valid_payload).status_code == 403
    ok = client.post("/v1/analyze", headers={"X-API-Key": TEST_KEY}, json=valid_payload)
    assert ok.status_code == 200

    # Batch > 500 -> HTTP 422 structured validation error
    too_big = [{**valid_payload, "source_record_id": f"b-{i}"} for i in range(501)]
    r422 = client.post("/v1/analyze/batch", headers={"X-API-Key": TEST_KEY}, json={"transactions": too_big})
    assert r422.status_code == 422
    assert r422.json()["error"] == "validation_error"

    # Unhandled exception -> masked 500 envelope
    app_err = create_app(repository=repo, api_key=TEST_KEY)
    def boom(_payload):
        raise RuntimeError("boom DE89370400440532013000")
    app_err.state.pipeline.analyze_one = boom
    c_err = TestClient(app_err, raise_server_exceptions=False)
    r500 = c_err.post("/v1/analyze", headers={"X-API-Key": TEST_KEY}, json=valid_payload)
    assert r500.status_code == 500
    assert r500.json()["error"] == "internal_error"
    assert "DE89370400440532013000" not in r500.text

    # Strict schema requires all 16 top-level fields
    schema = json.loads((SCHEMAS_DIR / "analysis-response.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    data = ok.json()
    validator.validate(data)
    assert len(schema["required"]) == 16
    for field in ("governance", "evidence", "warnings", "unverified_suggestions", "schema_version", "engine_version"):
        broken = {k: v for k, v in data.items() if k != field}
        with pytest.raises(JsonSchemaValidationError):
            validator.validate(broken)
