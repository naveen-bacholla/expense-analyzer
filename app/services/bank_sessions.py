"""Enable Banking PSD2 session & consent-expiry state stored in expense_app.sqlite.

Stores only session IDs, account UIDs, masked IBANs, consent expiry timestamps,
and sync metadata. Never stores raw IBANs or private keys.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import sqlite3
from pathlib import Path
from typing import Any

from app.services.expense_app import DEFAULT_STATE_DB

REMINDER_THRESHOLDS_DAYS = (14, 7, 1)


def mask_iban(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = re.sub(r"\s+", "", str(raw)).upper()
    if len(cleaned) < 8:
        return "****"
    return f"{cleaned[:2]}** **** **** **** {cleaned[-4:]}"


def _parse_iso_utc(ts: str) -> dt.datetime:
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(s)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _sanitize_accounts(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sanitized: list[dict[str, Any]] = []
    for acc in accounts:
        uid = str(acc.get("uid") or "").strip()
        if not uid:
            continue
        raw_iban = acc.get("iban") or (acc.get("account_id") or {}).get("iban")
        masked = acc.get("iban_masked") or (mask_iban(raw_iban) if raw_iban else "")
        sanitized.append({
            "uid": uid,
            "iban_masked": masked,
            "name": str(acc.get("name") or acc.get("product") or acc.get("details") or "Bank Account")[:80],
            "currency": str(acc.get("currency") or "EUR").upper()[:8],
            "cash_account_type": str(acc.get("cash_account_type") or "")[:16],
        })
    return sanitized


class BankSessionStore:
    def __init__(self, db_path: Path | str = DEFAULT_STATE_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS bank_sessions (
                    session_id TEXT PRIMARY KEY,
                    provider TEXT NOT NULL DEFAULT 'enable_banking',
                    aspsp_name TEXT NOT NULL,
                    aspsp_country TEXT NOT NULL DEFAULT 'DE',
                    status TEXT NOT NULL DEFAULT 'active',
                    accounts_json TEXT NOT NULL,
                    valid_until TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_sync_at TEXT,
                    last_sync_status TEXT,
                    last_sync_count INTEGER NOT NULL DEFAULT 0,
                    last_sync_error TEXT
                )
                """
            )
            c.execute(
                """
                CREATE TABLE IF NOT EXISTS bank_auth_states (
                    state TEXT PRIMARY KEY,
                    aspsp_name TEXT NOT NULL,
                    aspsp_country TEXT NOT NULL DEFAULT 'DE',
                    valid_until_requested TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    used_at TEXT
                )
                """
            )

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path))
        c.row_factory = sqlite3.Row
        return c

    def record_auth_state(
        self,
        state: str,
        aspsp_name: str,
        aspsp_country: str = "DE",
        valid_until_requested: str = "",
    ) -> dict[str, Any]:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            c.execute(
                """
                INSERT OR REPLACE INTO bank_auth_states
                (state, aspsp_name, aspsp_country, valid_until_requested, created_at, used_at)
                VALUES (?,?,?,?,?,NULL)
                """,
                (state.strip(), aspsp_name.strip(), aspsp_country.strip().upper(), valid_until_requested, now),
            )
            return dict(c.execute("SELECT * FROM bank_auth_states WHERE state=?", (state.strip(),)).fetchone())

    def consume_auth_state(self, state: str) -> dict[str, Any] | None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM bank_auth_states WHERE state=?", (state.strip(),)).fetchone()
            if not row:
                return None
            c.execute("UPDATE bank_auth_states SET used_at=? WHERE state=?", (now, state.strip()))
            return dict(c.execute("SELECT * FROM bank_auth_states WHERE state=?", (state.strip(),)).fetchone())

    def save_session(
        self,
        session_id: str,
        aspsp_name: str,
        aspsp_country: str,
        accounts: list[dict[str, Any]],
        valid_until: str,
        provider: str = "enable_banking",
        state: str | None = None,
    ) -> dict[str, Any]:
        sid = session_id.strip()
        if not sid:
            raise ValueError("session_id is required")
        valid_dt = _parse_iso_utc(valid_until)
        safe_accounts = _sanitize_accounts(accounts)
        if not safe_accounts:
            raise ValueError("At least one account with uid is required")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            c.execute(
                "UPDATE bank_sessions SET status='superseded', updated_at=? WHERE provider=? AND status='active' AND session_id != ?",
                (now, provider, sid),
            )
            c.execute(
                """
                INSERT INTO bank_sessions (
                    session_id, provider, aspsp_name, aspsp_country, status,
                    accounts_json, valid_until, created_at, updated_at
                ) VALUES (?,?,?,?,'active',?,?,?,?)
                ON CONFLICT(session_id) DO UPDATE SET
                    aspsp_name=excluded.aspsp_name,
                    aspsp_country=excluded.aspsp_country,
                    status='active',
                    accounts_json=excluded.accounts_json,
                    valid_until=excluded.valid_until,
                    updated_at=excluded.updated_at
                """,
                (
                    sid,
                    provider,
                    aspsp_name.strip(),
                    aspsp_country.strip().upper(),
                    json.dumps(safe_accounts),
                    valid_dt.isoformat(),
                    now,
                    now,
                ),
            )
            if state:
                c.execute("UPDATE bank_auth_states SET used_at=? WHERE state=?", (now, state.strip()))
        return self.get_active_session(provider=provider)["session"]

    def get_active_session(
        self,
        provider: str = "enable_banking",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any]:
        ref = now_utc or dt.datetime.now(dt.timezone.utc)
        with self._conn() as c:
            row = c.execute(
                "SELECT * FROM bank_sessions WHERE provider=? AND status='active' ORDER BY updated_at DESC LIMIT 1",
                (provider,),
            ).fetchone()
        if not row:
            return {"connected": False, "session": None}
        item = dict(row)
        item["accounts"] = json.loads(item.pop("accounts_json") or "[]")
        valid_dt = _parse_iso_utc(item["valid_until"])
        seconds_left = (valid_dt - ref).total_seconds()
        days_left = math.ceil(seconds_left / 86400.0) if seconds_left > 0 else 0
        item["days_remaining"] = int(days_left)
        item["is_expired"] = seconds_left <= 0
        return {"connected": True, "session": item}

    def record_sync(
        self,
        session_id: str,
        status: str,
        synced_count: int = 0,
        error_message: str | None = None,
        synced_at: str | None = None,
    ) -> dict[str, Any]:
        now = synced_at or dt.datetime.now(dt.timezone.utc).isoformat()
        err = (error_message[:300] if error_message else None)
        with self._conn() as c:
            row = c.execute("SELECT * FROM bank_sessions WHERE session_id=?", (session_id,)).fetchone()
            if not row:
                raise ValueError(f"Session '{session_id}' not found")
            c.execute(
                """
                UPDATE bank_sessions
                SET last_sync_at=?, last_sync_status=?, last_sync_count=?, last_sync_error=?, updated_at=?
                WHERE session_id=?
                """,
                (now, status.strip()[:32], int(synced_count), err, now, session_id),
            )
            updated = dict(c.execute("SELECT * FROM bank_sessions WHERE session_id=?", (session_id,)).fetchone())
        updated["accounts"] = json.loads(updated.pop("accounts_json") or "[]")
        return updated

    def get_due_consent_reminder(
        self,
        provider: str = "enable_banking",
        now_utc: dt.datetime | None = None,
    ) -> dict[str, Any] | None:
        info = self.get_active_session(provider=provider, now_utc=now_utc)
        if not info["connected"]:
            return None
        sess = info["session"]
        days_left = sess["days_remaining"]
        if sess["is_expired"] or days_left <= 0:
            threshold = 0
        else:
            # Pick the tightest crossed threshold among (14, 7, 1)
            crossed = [t for t in REMINDER_THRESHOLDS_DAYS if days_left <= t]
            if not crossed:
                return None
            threshold = min(crossed)
        return {
            "session_id": sess["session_id"],
            "aspsp_name": sess["aspsp_name"],
            "valid_until": sess["valid_until"],
            "days_remaining": days_left,
            "threshold_days": threshold,
            "dedup_key": f"bank_consent_expiry:{sess['session_id']}:d{threshold}",
        }
