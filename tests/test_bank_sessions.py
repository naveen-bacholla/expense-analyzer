"""Tests for Enable Banking session storage, IBAN masking, and consent expiry reminders."""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from app.services.bank_sessions import BankSessionStore, mask_iban
from app.services.notification_hub import NotificationHub

HDR = {"X-API-Key": os.environ.get("ENGINE_API_KEY", "test-secret-key")}


def test_mask_iban_hides_middle() -> None:
    masked = mask_iban("DE89 3704 0044 0532 0130 00")
    assert masked == "DE** **** **** **** 3000"
    assert "3704" not in masked
    assert "0532" not in masked


def test_session_store_masks_iban_supersedes_and_records_sync(tmp_path: Path) -> None:
    db = tmp_path / "expense_app.sqlite"
    store = BankSessionStore(db)
    assert store.get_active_session()["connected"] is False

    valid_1 = (dt.datetime(2027, 4, 1, 12, 0, tzinfo=dt.timezone.utc)).isoformat()
    store.save_session(
        session_id="sess-1",
        aspsp_name="Deutsche Bank",
        aspsp_country="DE",
        accounts=[{"uid": "acc-1", "account_id": {"iban": "DE89370400440532013000"}, "currency": "EUR", "name": "AktivKonto"}],
        valid_until=valid_1,
    )
    # Raw IBAN must never exist in SQLite
    raw_blob = sqlite3.connect(str(db)).execute("SELECT accounts_json FROM bank_sessions WHERE session_id='sess-1'").fetchone()[0]
    assert "370400440532" not in raw_blob
    assert "DE** **** **** **** 3000" in raw_blob

    valid_2 = (dt.datetime(2027, 6, 1, 12, 0, tzinfo=dt.timezone.utc)).isoformat()
    store.save_session(
        session_id="sess-2",
        aspsp_name="Deutsche Bank",
        aspsp_country="DE",
        accounts=[{"uid": "acc-2", "iban": "DE12500105170648489890", "currency": "EUR"}],
        valid_until=valid_2,
    )
    active = store.get_active_session(now_utc=dt.datetime(2027, 5, 22, 12, 0, tzinfo=dt.timezone.utc))
    assert active["connected"] is True
    assert active["session"]["session_id"] == "sess-2"
    assert active["session"]["days_remaining"] == 10
    assert active["session"]["is_expired"] is False

    rec = store.record_sync("sess-2", status="ok", synced_count=7)
    assert rec["last_sync_status"] == "ok"
    assert rec["last_sync_count"] == 7


def test_consent_expiry_reminders_at_14_7_1_days_deduped(tmp_path: Path) -> None:
    db = tmp_path / "expense_app.sqlite"
    store = BankSessionStore(db)
    hub = NotificationHub(db)
    valid = dt.datetime(2027, 3, 20, 12, 0, tzinfo=dt.timezone.utc)
    store.save_session(
        session_id="sess-exp",
        aspsp_name="Deutsche Bank",
        aspsp_country="DE",
        accounts=[{"uid": "acc-1", "iban": "DE89370400440532013000"}],
        valid_until=valid.isoformat(),
    )

    # 20 days left -> no reminder
    r20 = hub.build_and_queue_due_digests([], {}, now_utc=valid - dt.timedelta(days=20), bank_session_store=store)
    assert not any(k.startswith("bank_consent_expiry:") for k in r20["newly_queued"])

    # 14 days left -> d14 queued once, not twice
    r14a = hub.build_and_queue_due_digests([], {}, now_utc=valid - dt.timedelta(days=14), bank_session_store=store)
    r14b = hub.build_and_queue_due_digests([], {}, now_utc=valid - dt.timedelta(days=13), bank_session_store=store)
    assert "bank_consent_expiry:sess-exp:d14" in r14a["newly_queued"]
    assert not any(k.startswith("bank_consent_expiry:") for k in r14b["newly_queued"])

    # 7 days left -> d7 queued once
    r7 = hub.build_and_queue_due_digests([], {}, now_utc=valid - dt.timedelta(days=7), bank_session_store=store)
    assert "bank_consent_expiry:sess-exp:d7" in r7["newly_queued"]

    # 1 day left -> d1 queued once
    r1 = hub.build_and_queue_due_digests([], {}, now_utc=valid - dt.timedelta(days=1), bank_session_store=store)
    assert "bank_consent_expiry:sess-exp:d1" in r1["newly_queued"]


def test_bank_api_endpoints_require_key_and_persist(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ENGINE_API_KEY", "test-secret-key")
    db = tmp_path / "expense_app.sqlite"
    monkeypatch.setattr(app.state, "app_state_db", db, raising=False)
    monkeypatch.setattr(app.state, "bank_session_store", BankSessionStore(db), raising=False)
    monkeypatch.setattr(app.state, "notification_hub", NotificationHub(db), raising=False)

    client = TestClient(app)
    assert client.get("/v1/app/bank/sessions/active").status_code == 401
    r0 = client.get("/v1/app/bank/sessions/active", headers={"X-API-Key": "test-secret-key"})
    assert r0.status_code == 200 and r0.json()["connected"] is False

    r_st = client.post("/v1/app/bank/auth-state", headers={"X-API-Key": "test-secret-key"}, json={
        "state": "st-123", "aspsp_name": "Deutsche Bank", "aspsp_country": "DE", "valid_until_requested": "2027-06-01T00:00:00Z"
    })
    assert r_st.status_code == 200

    r_save = client.post("/v1/app/bank/sessions", headers={"X-API-Key": "test-secret-key"}, json={
        "session_id": "sess-api-1",
        "aspsp_name": "Deutsche Bank",
        "aspsp_country": "DE",
        "accounts": [{"uid": "u-1", "account_id": {"iban": "DE89370400440532013000"}, "currency": "EUR"}],
        "valid_until": "2027-06-01T00:00:00Z",
        "state": "st-123",
    })
    assert r_save.status_code == 200
    assert r_save.json()["session"]["accounts"][0]["iban_masked"] == "DE** **** **** **** 3000"

    r_sync = client.post("/v1/app/bank/sessions/sess-api-1/sync", headers={"X-API-Key": "test-secret-key"}, json={
        "status": "ok", "synced_count": 3
    })
    assert r_sync.status_code == 200 and r_sync.json()["session"]["last_sync_count"] == 3
