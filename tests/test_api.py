"""FastAPI endpoint, X-API-Key auth, and structured error tests."""
from __future__ import annotations
import json
from pathlib import Path
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from app.main import create_app
from app.repositories.knowledge_repository import InMemoryKnowledgeRepository

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SCHEMAS_DIR = Path(__file__).resolve().parent.parent / "schemas"
TEST_KEY = "synth-test-api-key-not-a-secret"

def _client(api_key: str | None = TEST_KEY) -> TestClient:
    repo = InMemoryKnowledgeRepository.from_json_file(FIXTURES_DIR / "synthetic_knowledge.json")
    return TestClient(create_app(repository=repo, api_key=api_key))

def test_health_and_version() -> None:
    client = _client()
    h = client.get("/health")
    assert h.status_code == 200
    body = h.json()
    assert body["status"] == "ok"
    assert body["governance"]["writes_to_ledger"] is False
    assert body["governance"]["final_decision_authority"] == "n8n"

    v = client.get("/version")
    assert v.status_code == 200
    assert v.json()["version"] == "0.1.0"
    assert v.json()["calibrated_confidence_enabled"] is False
    assert "third_party_transfer" in v.json()["transaction_types"]

def test_analyze_endpoint_and_schema() -> None:
    client = _client()
    schema = json.loads((SCHEMAS_DIR / "analysis-response.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    resp = client.post(
        "/v1/analyze",
        headers={"X-API-Key": TEST_KEY},
        json={
            "source_channel": "csv_import",
            "source_record_id": "api-001",
            "payment_direction": "debit",
            "amount": 19.95,
            "currency": "EUR",
            "booking_date": "2026-12-12",
            "counterparty_name": "FreshMart",
            "description": "FreshMart purchase",
            "payment_method": "card",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    validator.validate(data)
    assert data["classification"]["category"] == "Groceries"

def test_analyze_rejects_malformed_requests() -> None:
    client = _client()
    hdrs = {"X-API-Key": TEST_KEY}
    r1 = client.post("/v1/analyze", headers=hdrs, json={"source_channel": "csv_import", "source_record_id": "bad-amt", "payment_direction": "debit", "amount": -5, "currency": "EUR"})
    assert r1.status_code == 422
    assert r1.json()["error"] == "validation_error"
    assert client.post("/v1/analyze", headers=hdrs, json={"source_channel": "csv_import", "source_record_id": "bad-cur", "payment_direction": "debit", "amount": 5, "currency": "EURO"}).status_code == 422
    assert client.post("/v1/analyze", headers=hdrs, json={"source_channel": "csv_import", "source_record_id": "bad-extra", "payment_direction": "debit", "amount": 5, "currency": "EUR", "unexpected_field": 1}).status_code == 422

def test_batch_endpoint() -> None:
    client = _client()
    items = json.loads((FIXTURES_DIR / "synthetic_transactions.json").read_text(encoding="utf-8"))
    resp = client.post(
        "/v1/analyze/batch",
        headers={"X-API-Key": TEST_KEY},
        json={"transactions": items, "check_intra_batch_duplicates": True},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_received"] == len(items)
    assert data["total_analyzed"] == len(items)
    assert data["governance"]["sends_telegram"] is False
