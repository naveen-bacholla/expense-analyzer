"""Application-owned persistent manual ledger, idempotency store, and recoverable job queue.

Completely isolated from n8n's production `transactions` Data Table:
- Stores user-entered manual expenses & income persistently in app_state/expense_app.sqlite.
- Guarantees idempotency via unique idempotency_key (safe retries, zero duplicates).
- Supports corrections, reversals, and an immutable append-only audit trail.
- Provides a bounded exponential-backoff retry queue (dead-letter after max_attempts, zero silent loss).
- Masks IBANs, card numbers, API keys, and own-account aliases on write.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.policies.safety import mask_own_account_aliases, mask_sensitive_text
from app.services.expense_app import DEFAULT_STATE_DB, _resolve_category_alias

BERLIN_TZ = ZoneInfo("Europe/Berlin")


class AppLedgerStore:
    def __init__(self, db_path: Path = DEFAULT_STATE_DB, own_aliases: list[str] | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.own_aliases = list(own_aliases or [])
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS app_ledger_entries (
                    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    source_record_id TEXT UNIQUE NOT NULL,
                    source_channel TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    payment_direction TEXT NOT NULL,
                    flow_type TEXT NOT NULL,
                    amount REAL NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'EUR',
                    transaction_date TEXT NOT NULL,
                    transaction_time TEXT,
                    final_category TEXT NOT NULL,
                    extracted_merchant TEXT,
                    purpose_note TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS app_ledger_audit (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    before_json TEXT,
                    after_json TEXT,
                    reason TEXT NOT NULL,
                    event_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS app_job_queue (
                    job_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    job_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 5,
                    next_retry_at TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path))
        c.row_factory = sqlite3.Row
        return c

    def _mask(self, val: str | None) -> str:
        if not val:
            return ""
        s = mask_sensitive_text(str(val)) or ""
        return (mask_own_account_aliases(s, self.own_aliases) or "").strip()

    def _audit(self, c: sqlite3.Connection, entry_id: int, action: str, actor: str, reason: str, before: dict | None, after: dict | None) -> None:
        c.execute(
            "INSERT INTO app_ledger_audit (entry_id, action, actor, before_json, after_json, reason, event_at) VALUES (?,?,?,?,?,?,?)",
            (
                entry_id, action, self._mask(actor),
                json.dumps(before, ensure_ascii=False) if before else None,
                json.dumps(after, ensure_ascii=False) if after else None,
                self._mask(reason),
                dt.datetime.now(dt.timezone.utc).isoformat(),
            ),
        )

    def add_manual_entry(
        self,
        kind: str,
        amount: float,
        text: str,
        category: str | None = None,
        date_iso: str | None = None,
        idempotency_key: str | None = None,
        actor: str = "owner",
        source_channel: str = "app_manual",
    ) -> dict[str, Any]:
        if kind not in {"expense", "income"}:
            raise ValueError("kind must be 'expense' or 'income'")
        amt = round(float(amount), 2)
        if amt <= 0 or amt > 1_000_000:
            raise ValueError("amount must be > 0 and <= 1,000,000 EUR")
        now_berlin = dt.datetime.now(BERLIN_TZ)
        tx_date = date_iso[:10] if date_iso else now_berlin.date().isoformat()
        dt.date.fromisoformat(tx_date)
        tx_time = now_berlin.strftime("%H:%M:%S")
        note = self._mask(text) or ("Manual income" if kind == "income" else "Manual expense")
        if kind == "income":
            flow_type, direction, cat = "income", "credit", "Income"
        else:
            flow_type, direction = "expense", "debit"
            cat = _resolve_category_alias(category) or _resolve_category_alias(note.split()[0] if note.split() else "") or "Other"

        if not idempotency_key:
            raw_k = f"{source_channel}|{kind}|{amt:.2f}|{tx_date}|{note.lower()}"
            idempotency_key = "idem:" + hashlib.sha256(raw_k.encode("utf-8")).hexdigest()[:24]

        now_utc = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            existing = c.execute("SELECT * FROM app_ledger_entries WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            if existing:
                return {"deduplicated": True, "entry": dict(existing)}
            srid = f"app_manual:{idempotency_key.split(':', 1)[-1]}"
            cur = c.execute(
                """
                INSERT INTO app_ledger_entries (
                    idempotency_key, source_record_id, source_channel, kind, payment_direction, flow_type,
                    amount, currency, transaction_date, transaction_time, final_category, extracted_merchant,
                    purpose_note, status, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (idempotency_key, srid, source_channel, kind, direction, flow_type, amt, "EUR", tx_date, tx_time, cat, note[:60], note, "active", now_utc, now_utc),
            )
            eid = cur.lastrowid
            row = dict(c.execute("SELECT * FROM app_ledger_entries WHERE entry_id=?", (eid,)).fetchone())
            self._audit(c, eid, "MANUAL_CREATED", actor, f"Saved manual {kind}", None, row)
            return {"deduplicated": False, "entry": row}

    def correct_entry(self, entry_id: int, category: str | None, note: str | None, actor: str, reason: str) -> dict[str, Any]:
        if not reason.strip():
            raise ValueError("Correction requires a reason")
        now_utc = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM app_ledger_entries WHERE entry_id=?", (entry_id,)).fetchone()
            if not row:
                raise ValueError(f"Entry {entry_id} not found")
            if row["status"] == "reversed":
                raise ValueError("Cannot correct a reversed entry")
            before = dict(row)
            new_cat = row["final_category"]
            if category is not None:
                if row["kind"] == "income":
                    new_cat = "Income"
                else:
                    resolved = _resolve_category_alias(category)
                    if not resolved:
                        raise ValueError(f"Unsupported category '{category}'")
                    new_cat = resolved
            new_note = self._mask(note) if note is not None else row["purpose_note"]
            c.execute(
                "UPDATE app_ledger_entries SET final_category=?, purpose_note=?, updated_at=? WHERE entry_id=?",
                (new_cat, new_note, now_utc, entry_id),
            )
            after = dict(c.execute("SELECT * FROM app_ledger_entries WHERE entry_id=?", (entry_id,)).fetchone())
            self._audit(c, entry_id, "MANUAL_CORRECTED", actor, reason, before, after)
            return after

    def reverse_entry(self, entry_id: int, actor: str, reason: str) -> dict[str, Any]:
        if not reason.strip():
            raise ValueError("Reversal requires a reason")
        now_utc = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM app_ledger_entries WHERE entry_id=?", (entry_id,)).fetchone()
            if not row:
                raise ValueError(f"Entry {entry_id} not found")
            if row["status"] == "reversed":
                raise ValueError("Entry already reversed")
            before = dict(row)
            c.execute("UPDATE app_ledger_entries SET status='reversed', updated_at=? WHERE entry_id=?", (now_utc, entry_id))
            after = dict(c.execute("SELECT * FROM app_ledger_entries WHERE entry_id=?", (entry_id,)).fetchone())
            self._audit(c, entry_id, "MANUAL_REVERSED", actor, reason, before, after)
            return after

    def list_active_as_transactions(self) -> list[dict[str, Any]]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM app_ledger_entries WHERE status='active' ORDER BY entry_id").fetchall()
        return [
            {
                "id": f"M{r['entry_id']}",
                "source_record_id": r["source_record_id"],
                "tx_fingerprint": r["idempotency_key"],
                "source_channel": r["source_channel"],
                "payment_direction": r["payment_direction"],
                "flow_type": r["flow_type"],
                "amount": r["amount"],
                "amount_base": r["amount"],
                "currency": r["currency"],
                "transaction_date": r["transaction_date"],
                "transaction_time": r["transaction_time"],
                "extracted_merchant": r["extracted_merchant"],
                "purpose_note": r["purpose_note"],
                "final_category": r["final_category"],
                "review_status": "user_confirmed",
                "origin": "manual_app_ledger",
            }
            for r in rows
        ]

    def list_all(self) -> dict[str, Any]:
        with self._conn() as c:
            entries = [dict(r) for r in c.execute("SELECT * FROM app_ledger_entries ORDER BY entry_id DESC").fetchall()]
            audit = [dict(r) for r in c.execute("SELECT * FROM app_ledger_audit ORDER BY audit_id DESC").fetchall()]
        return {"entries": entries, "audit_events": audit}

    # --- Recoverable Failed-Job Queue (bounded exponential backoff, no infinite retries) ---
    def enqueue_job(self, job_type: str, payload: dict[str, Any], idempotency_key: str, max_attempts: int = 5) -> dict[str, Any]:
        now_utc = dt.datetime.now(dt.timezone.utc).isoformat()
        safe_payload = {k: self._mask(v) if isinstance(v, str) else v for k, v in payload.items()}
        with self._conn() as c:
            existing = c.execute("SELECT * FROM app_job_queue WHERE idempotency_key=?", (idempotency_key,)).fetchone()
            if existing:
                return {"deduplicated": True, "job": dict(existing)}
            cur = c.execute(
                "INSERT INTO app_job_queue (idempotency_key, job_type, payload_json, status, attempts, max_attempts, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (idempotency_key, job_type, json.dumps(safe_payload, ensure_ascii=False), "pending", 0, max(1, min(10, int(max_attempts))), now_utc, now_utc),
            )
            return {"deduplicated": False, "job": dict(c.execute("SELECT * FROM app_job_queue WHERE job_id=?", (cur.lastrowid,)).fetchone())}

    def record_job_failure(self, job_id: int, error_message: str, base_backoff_sec: int = 30) -> dict[str, Any]:
        now = dt.datetime.now(dt.timezone.utc)
        with self._conn() as c:
            row = c.execute("SELECT * FROM app_job_queue WHERE job_id=?", (job_id,)).fetchone()
            if not row:
                raise ValueError(f"Job {job_id} not found")
            attempts = int(row["attempts"]) + 1
            max_att = int(row["max_attempts"])
            safe_err = self._mask(error_message)[:300]
            if attempts >= max_att:
                status, next_retry = "dead_letter", None
            else:
                delay = min(3600, base_backoff_sec * (2 ** (attempts - 1)))
                status = "retry_scheduled"
                next_retry = (now + dt.timedelta(seconds=delay)).isoformat()
            c.execute(
                "UPDATE app_job_queue SET status=?, attempts=?, next_retry_at=?, last_error=?, updated_at=? WHERE job_id=?",
                (status, attempts, next_retry, safe_err, now.isoformat(), job_id),
            )
            return dict(c.execute("SELECT * FROM app_job_queue WHERE job_id=?", (job_id,)).fetchone())

    def complete_job(self, job_id: int) -> dict[str, Any]:
        now_utc = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            c.execute("UPDATE app_job_queue SET status='completed', next_retry_at=NULL, updated_at=? WHERE job_id=?", (now_utc, job_id))
            row = c.execute("SELECT * FROM app_job_queue WHERE job_id=?", (job_id,)).fetchone()
            if not row:
                raise ValueError(f"Job {job_id} not found")
            return dict(row)

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM app_job_queue ORDER BY job_id DESC").fetchall()]
