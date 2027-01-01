"""Phase R — Isolated human-supervised pilot review, approval, reversal & audit manager.

Operates strictly against an isolated SQLite ledger (never production n8n SQLite).
Enforces explicit human approval, safety holds, emergency stop, corrections, reversals,
and an append-only audit trail. Privacy-masks sensitive fields on ingest and display.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.policies.safety import mask_own_account_aliases, mask_sensitive_text
from app.policies.taxonomy import APPROVED_CATEGORY_SET, TransactionType

DEFAULT_DB = ROOT / "pilot" / "data" / "pilot_ledger.sqlite"
VALID_TYPES = frozenset(t.value for t in TransactionType)
HELD_TYPES = frozenset({"own_transfer", "third_party_transfer", "refund", "reversal", "unknown"})


class PilotError(RuntimeError):
    """Explicit safety or workflow violation inside the isolated pilot manager."""


class PilotManager:
    def __init__(self, db_path: Path = DEFAULT_DB, own_aliases: list[str] | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.own_aliases = list(own_aliases or [])
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path))
        c.row_factory = sqlite3.Row
        return c

    def _mask(self, val: str | None) -> str:
        if val is None:
            return ""
        s = mask_sensitive_text(str(val)) or ""
        return (mask_own_account_aliases(s, self.own_aliases) or "").strip()

    def _init_schema(self) -> None:
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS pilot_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pilot_proposals (
                    source_record_id TEXT PRIMARY KEY,
                    original_tx_json TEXT NOT NULL,
                    engine_suggestion_json TEXT NOT NULL,
                    evidence_json TEXT NOT NULL,
                    safety_holds_json TEXT NOT NULL,
                    decision_status TEXT NOT NULL,
                    applied_category TEXT,
                    applied_type TEXT,
                    applied_merchant TEXT,
                    reviewer TEXT,
                    decision_note TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pilot_audit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_at TEXT NOT NULL,
                    source_record_id TEXT,
                    action TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    before_json TEXT,
                    after_json TEXT,
                    reason TEXT NOT NULL
                );
                """
            )
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            c.execute(
                "INSERT OR IGNORE INTO pilot_state (key, value, updated_at) VALUES ('emergency_stop', 'false', ?)",
                (now,),
            )

    def _log(
        self,
        c: sqlite3.Connection,
        action: str,
        actor: str,
        reason: str,
        source_record_id: str | None = None,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
    ) -> None:
        c.execute(
            """
            INSERT INTO pilot_audit_events (event_at, source_record_id, action, actor, before_json, after_json, reason)
            VALUES (?,?,?,?,?,?,?)
            """,
            (
                dt.datetime.now(dt.timezone.utc).isoformat(),
                source_record_id,
                action,
                self._mask(actor),
                json.dumps(before, ensure_ascii=False) if before is not None else None,
                json.dumps(after, ensure_ascii=False) if after is not None else None,
                self._mask(reason),
            ),
        )

    def is_emergency_stopped(self) -> bool:
        with self._conn() as c:
            row = c.execute("SELECT value FROM pilot_state WHERE key='emergency_stop'").fetchone()
            return bool(row and row["value"] == "true")

    def emergency_stop(self, actor: str, reason: str) -> None:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            c.execute(
                "UPDATE pilot_state SET value='true', updated_at=? WHERE key='emergency_stop'",
                (now,),
            )
            self._log(c, "EMERGENCY_STOP", actor, reason, after={"emergency_stop": True})

    def resume(self, actor: str, reason: str) -> None:
        if not reason or len(reason.strip()) < 5:
            raise PilotError("Resume requires explicit written reason (>= 5 chars).")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            c.execute(
                "UPDATE pilot_state SET value='false', updated_at=? WHERE key='emergency_stop'",
                (now,),
            )
            self._log(c, "EMERGENCY_RESUME", actor, reason, after={"emergency_stop": False})

    def _compute_holds(self, orig: dict[str, Any], sugg: dict[str, Any]) -> list[str]:
        holds: list[str] = []
        if sugg.get("merchant_status") in {"unresolved", "ambiguous"}:
            holds.append(f"merchant_{sugg.get('merchant_status')}")
        if sugg.get("duplicate_status") not in {None, "", "unique"}:
            holds.append(f"duplicate:{sugg.get('duplicate_status')}")
        if sugg.get("engine_transaction_type") in HELD_TYPES:
            holds.append(f"type:{sugg.get('engine_transaction_type')}")
        if orig.get("payment_method") == "sepa_transfer" and not str(orig.get("description") or "").strip():
            holds.append("blank_sepa_description")
        if any(str(w).startswith("DATE_DISCREPANCY") for w in sugg.get("warnings", [])):
            holds.append("date_discrepancy")
        if sugg.get("recommendation") in {"manual_review", "request_clarification", "flag_duplicate_review", "abstain"}:
            holds.append(f"recommendation:{sugg.get('recommendation')}")
        return holds

    def submit_proposal(
        self,
        source_record_id: str,
        original_tx: dict[str, Any],
        engine_suggestion: dict[str, Any],
        evidence: list[dict[str, Any]],
    ) -> dict[str, Any]:
        orig_safe = {k: self._mask(v) if isinstance(v, str) else v for k, v in original_tx.items()}
        sugg_safe = {
            k: ([self._mask(x) for x in v] if k == "warnings" else (self._mask(v) if isinstance(v, str) else v))
            for k, v in engine_suggestion.items()
        }
        ev_safe = [{k: self._mask(v) if isinstance(v, str) else v for k, v in e.items()} for e in evidence]
        holds = self._compute_holds(orig_safe, sugg_safe)
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            if c.execute("SELECT 1 FROM pilot_proposals WHERE source_record_id=?", (source_record_id,)).fetchone():
                raise PilotError(f"Proposal '{source_record_id}' already exists; refusing overwrite.")
            c.execute(
                """
                INSERT INTO pilot_proposals (
                    source_record_id, original_tx_json, engine_suggestion_json, evidence_json,
                    safety_holds_json, decision_status, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    source_record_id,
                    json.dumps(orig_safe, ensure_ascii=False),
                    json.dumps(sugg_safe, ensure_ascii=False),
                    json.dumps(ev_safe, ensure_ascii=False),
                    json.dumps(holds, ensure_ascii=False),
                    "pending_human_review",
                    now,
                    now,
                ),
            )
            self._log(c, "PROPOSAL_SUBMITTED", "shadow_engine", "Advisory proposal queued for human review.", source_record_id, after={"holds": holds})
        return self.get_proposal_view(source_record_id)

    def get_proposal_view(self, source_record_id: str) -> dict[str, Any]:
        with self._conn() as c:
            row = c.execute("SELECT * FROM pilot_proposals WHERE source_record_id=?", (source_record_id,)).fetchone()
            if not row:
                raise PilotError(f"Proposal '{source_record_id}' not found.")
            return {
                "source_record_id": row["source_record_id"],
                "original_transaction": json.loads(row["original_tx_json"]),
                "engine_suggestion": json.loads(row["engine_suggestion_json"]),
                "supporting_evidence": json.loads(row["evidence_json"]),
                "safety_holds": json.loads(row["safety_holds_json"]),
                "human_decision": {
                    "decision_status": row["decision_status"],
                    "applied_category": row["applied_category"],
                    "applied_type": row["applied_type"],
                    "applied_merchant": row["applied_merchant"],
                    "reviewer": row["reviewer"],
                    "decision_note": row["decision_note"],
                },
            }

    def approve(
        self,
        source_record_id: str,
        reviewer: str,
        tx_type: str,
        category: str | None,
        merchant: str | None,
        reason: str,
        override_safety_holds: bool = False,
    ) -> dict[str, Any]:
        if self.is_emergency_stopped():
            raise PilotError("EMERGENCY STOP ACTIVE: all approvals are blocked.")
        if not reviewer.strip() or not reason.strip():
            raise PilotError("Explicit reviewer identity and written reason are required.")
        if tx_type not in VALID_TYPES:
            raise PilotError(f"Invalid transaction type '{tx_type}'.")
        if category is not None and category not in APPROVED_CATEGORY_SET:
            raise PilotError(f"Category '{category}' is not in the canonical 15 categories.")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM pilot_proposals WHERE source_record_id=?", (source_record_id,)).fetchone()
            if not row:
                raise PilotError(f"Proposal '{source_record_id}' not found.")
            if row["decision_status"] not in {"pending_human_review", "reversed"}:
                raise PilotError(f"Cannot approve proposal in state '{row['decision_status']}'.")
            holds = json.loads(row["safety_holds_json"])
            if holds and not override_safety_holds:
                raise PilotError(f"Safety holds active {holds}; explicit override_safety_holds=True required.")
            before = {
                "decision_status": row["decision_status"],
                "applied_category": row["applied_category"],
                "applied_type": row["applied_type"],
                "applied_merchant": row["applied_merchant"],
            }
            after = {
                "decision_status": "approved",
                "applied_category": category,
                "applied_type": tx_type,
                "applied_merchant": self._mask(merchant) if merchant else None,
            }
            c.execute(
                """
                UPDATE pilot_proposals
                SET decision_status='approved', applied_category=?, applied_type=?, applied_merchant=?,
                    reviewer=?, decision_note=?, updated_at=?
                WHERE source_record_id=?
                """,
                (category, tx_type, after["applied_merchant"], self._mask(reviewer), self._mask(reason), now, source_record_id),
            )
            action = "APPROVED_WITH_OVERRIDE" if holds else "APPROVED"
            self._log(c, action, reviewer, reason, source_record_id, before=before, after=after)
        return self.get_proposal_view(source_record_id)

    def correct(
        self,
        source_record_id: str,
        reviewer: str,
        tx_type: str,
        category: str | None,
        merchant: str | None,
        reason: str,
    ) -> dict[str, Any]:
        if self.is_emergency_stopped():
            raise PilotError("EMERGENCY STOP ACTIVE: corrections are blocked.")
        if tx_type not in VALID_TYPES:
            raise PilotError(f"Invalid transaction type '{tx_type}'.")
        if category is not None and category not in APPROVED_CATEGORY_SET:
            raise PilotError(f"Category '{category}' is not in canonical 15 categories.")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM pilot_proposals WHERE source_record_id=?", (source_record_id,)).fetchone()
            if not row or row["decision_status"] not in {"approved", "corrected"}:
                raise PilotError("Only approved/corrected proposals can be corrected.")
            before = {
                "decision_status": row["decision_status"],
                "applied_category": row["applied_category"],
                "applied_type": row["applied_type"],
                "applied_merchant": row["applied_merchant"],
            }
            after = {
                "decision_status": "corrected",
                "applied_category": category,
                "applied_type": tx_type,
                "applied_merchant": self._mask(merchant) if merchant else None,
            }
            c.execute(
                """
                UPDATE pilot_proposals
                SET decision_status='corrected', applied_category=?, applied_type=?, applied_merchant=?,
                    reviewer=?, decision_note=?, updated_at=?
                WHERE source_record_id=?
                """,
                (category, tx_type, after["applied_merchant"], self._mask(reviewer), self._mask(reason), now, source_record_id),
            )
            self._log(c, "CORRECTED", reviewer, reason, source_record_id, before=before, after=after)
        return self.get_proposal_view(source_record_id)

    def reverse(self, source_record_id: str, reviewer: str, reason: str) -> dict[str, Any]:
        if not reviewer.strip() or not reason.strip():
            raise PilotError("Reversal requires reviewer and reason.")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM pilot_proposals WHERE source_record_id=?", (source_record_id,)).fetchone()
            if not row or row["decision_status"] not in {"approved", "corrected"}:
                raise PilotError("Only approved/corrected proposals can be reversed.")
            before = {
                "decision_status": row["decision_status"],
                "applied_category": row["applied_category"],
                "applied_type": row["applied_type"],
                "applied_merchant": row["applied_merchant"],
            }
            after = {
                "decision_status": "reversed",
                "applied_category": None,
                "applied_type": None,
                "applied_merchant": None,
            }
            c.execute(
                """
                UPDATE pilot_proposals
                SET decision_status='reversed', applied_category=NULL, applied_type=NULL, applied_merchant=NULL,
                    reviewer=?, decision_note=?, updated_at=?
                WHERE source_record_id=?
                """,
                (self._mask(reviewer), self._mask(reason), now, source_record_id),
            )
            self._log(c, "REVERSED", reviewer, reason, source_record_id, before=before, after=after)
        return self.get_proposal_view(source_record_id)

    def get_audit_trail(self, source_record_id: str | None = None) -> list[dict[str, Any]]:
        with self._conn() as c:
            if source_record_id:
                rows = c.execute("SELECT * FROM pilot_audit_events WHERE source_record_id=? ORDER BY event_id", (source_record_id,)).fetchall()
            else:
                rows = c.execute("SELECT * FROM pilot_audit_events ORDER BY event_id").fetchall()
            return [dict(r) for r in rows]

    def reject(self, source_record_id: str, reviewer: str, reason: str) -> dict[str, Any]:
        if self.is_emergency_stopped():
            raise PilotError("EMERGENCY STOP ACTIVE: rejections are blocked.")
        if not reviewer.strip() or not reason.strip():
            raise PilotError("Rejection requires reviewer and reason.")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM pilot_proposals WHERE source_record_id=?", (source_record_id,)).fetchone()
            if not row:
                raise PilotError(f"Proposal '{source_record_id}' not found.")
            before = {"decision_status": row["decision_status"]}
            c.execute(
                "UPDATE pilot_proposals SET decision_status='rejected', applied_category=NULL, applied_type=NULL, applied_merchant=NULL, reviewer=?, decision_note=?, updated_at=? WHERE source_record_id=?",
                (self._mask(reviewer), self._mask(reason), now, source_record_id),
            )
            self._log(c, "REJECTED", reviewer, reason, source_record_id, before=before, after={"decision_status": "rejected"})
        return self.get_proposal_view(source_record_id)

    def flag_duplicate(self, source_record_id: str, reviewer: str, partner_id: str | None, reason: str) -> dict[str, Any]:
        if not reviewer.strip() or not reason.strip():
            raise PilotError("Duplicate flag requires reviewer and reason.")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM pilot_proposals WHERE source_record_id=?", (source_record_id,)).fetchone()
            if not row:
                raise PilotError(f"Proposal '{source_record_id}' not found.")
            holds = json.loads(row["safety_holds_json"])
            tag = f"duplicate_flagged:{partner_id or 'unspecified'}"
            if tag not in holds:
                holds.append(tag)
            c.execute(
                "UPDATE pilot_proposals SET safety_holds_json=?, decision_status='duplicate_flagged', reviewer=?, decision_note=?, updated_at=? WHERE source_record_id=?",
                (json.dumps(holds, ensure_ascii=False), self._mask(reviewer), self._mask(reason), now, source_record_id),
            )
            self._log(c, "DUPLICATE_FLAGGED", reviewer, reason, source_record_id, after={"partner_id": partner_id})
        return self.get_proposal_view(source_record_id)

    def request_clarification(self, source_record_id: str, reviewer: str, reason: str) -> dict[str, Any]:
        if not reviewer.strip() or not reason.strip():
            raise PilotError("Clarification request requires reviewer and reason.")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM pilot_proposals WHERE source_record_id=?", (source_record_id,)).fetchone()
            if not row:
                raise PilotError(f"Proposal '{source_record_id}' not found.")
            c.execute(
                "UPDATE pilot_proposals SET decision_status='awaiting_clarification', reviewer=?, decision_note=?, updated_at=? WHERE source_record_id=?",
                (self._mask(reviewer), self._mask(reason), now, source_record_id),
            )
            self._log(c, "CLARIFICATION_REQUESTED", reviewer, reason, source_record_id, after={"decision_status": "awaiting_clarification"})
        return self.get_proposal_view(source_record_id)
