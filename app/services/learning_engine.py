"""Phase 0.4.0 — Persistent Verified Merchant & Category Learning System.

Only explicitly human-confirmed corrections become verified rules.
- Zero weak fuzzy matching: only exact, normalized_exact, and verified alias_exact.
- Rejects generic payment/settlement descriptors (PAYONE, PayPal, ABRECHNUNG KARTE, etc.).
- Detects conflicting rules and refuses auto-application until explicitly resolved.
- Append-only version history (never erases previous versions) with full revert support.
- Append-only audit log and per-match provenance tracking.
- Never retroactively modifies historical transactions.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from app.policies.safety import mask_own_account_aliases, mask_sensitive_text
from app.policies.taxonomy import APPROVED_CATEGORY_SET, TransactionType
from app.services.expense_app import DEFAULT_STATE_DB, _resolve_category_alias
from app.services.normalizer import normalize_text

VALID_TX_TYPES = frozenset(t.value for t in TransactionType)
VALID_MATCH_TYPES = frozenset({"exact", "normalized_exact", "alias_exact"})
VALID_RULE_STATUSES = frozenset({"active", "disabled", "retired", "conflict"})
GENERIC_DESCRIPTORS = frozenset({
    "abrechnung karte", "kartenzahlung", "lastschrift", "sepa lastschrift", "sepa-lastschrift",
    "paypal", "payone", "payone gmbh", "sumup", "stripe", "adyen", "klarna", "mollie",
    "deutsche bank", "deutsche bank ag", "db infoservices", "umsatz", "buchung",
    "ueberweisung", "transfer", "unknown", "n/a", "other", "payment", "debit", "credit",
    "remitly", "finion capital", "finion capital gmbh",
})
HIGH_VALUE_THRESHOLD_EUR = 200.0
RESTRICTED_TYPES = frozenset({"own_transfer", "third_party_transfer", "refund", "reversal", "unknown"})


class LearningError(ValueError):
    """Explicit validation, conflict, or safety error in the learning engine."""


class LearningEngine:
    def __init__(self, db_path: Path = DEFAULT_STATE_DB, own_aliases: list[str] | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.own_aliases = list(own_aliases or [])
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path))
        c.row_factory = sqlite3.Row
        return c

    def _mask(self, val: str | None) -> str:
        if not val:
            return ""
        s = mask_sensitive_text(str(val)) or ""
        return (mask_own_account_aliases(s, self.own_aliases) or "").strip()

    def _is_generic(self, norm_pat: str) -> bool:
        if not norm_pat or len(norm_pat) < 2:
            return True
        if norm_pat in GENERIC_DESCRIPTORS:
            return True
        if any(norm_pat.startswith(g + " ") and len(norm_pat) < len(g) + 3 for g in ("paypal", "sumup", "payone", "db infoservices")):
            return True
        return False

    def _init_schema(self) -> None:
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS learned_merchants (
                    merchant_key TEXT PRIMARY KEY,
                    canonical_name TEXT NOT NULL,
                    aliases_json TEXT NOT NULL DEFAULT '[]',
                    default_category TEXT,
                    default_transaction_type TEXT,
                    is_recurring INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'active',
                    source_transaction_id TEXT,
                    confirmation_method TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS learned_rules (
                    rule_id TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    merchant_key TEXT NOT NULL,
                    original_description TEXT NOT NULL,
                    normalized_pattern TEXT NOT NULL,
                    match_type TEXT NOT NULL,
                    confirmed_merchant TEXT NOT NULL,
                    confirmed_category TEXT,
                    confirmed_transaction_type TEXT,
                    is_recurring_identity INTEGER NOT NULL DEFAULT 0,
                    matching_conditions_json TEXT NOT NULL DEFAULT '{}',
                    priority INTEGER NOT NULL DEFAULT 100,
                    status TEXT NOT NULL DEFAULT 'active',
                    conflict_with_json TEXT NOT NULL DEFAULT '[]',
                    source_transaction_id TEXT NOT NULL,
                    confirmation_method TEXT NOT NULL,
                    confirmed_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS learned_rule_versions (
                    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rule_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    changed_by TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    saved_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS learned_rule_audit (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_at TEXT NOT NULL,
                    rule_id TEXT,
                    merchant_key TEXT,
                    action TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    detail_json TEXT
                );
                CREATE TABLE IF NOT EXISTS learned_rule_matches (
                    match_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    matched_at TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    rule_version INTEGER NOT NULL,
                    transaction_id TEXT NOT NULL,
                    applied INTEGER NOT NULL,
                    outcome TEXT NOT NULL,
                    reason TEXT
                );
                """
            )

    def _audit(
        self,
        c: sqlite3.Connection,
        action: str,
        actor: str,
        reason: str,
        rule_id: str | None = None,
        merchant_key: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        c.execute(
            "INSERT INTO learned_rule_audit (event_at, rule_id, merchant_key, action, actor, reason, detail_json) VALUES (?,?,?,?,?,?,?)",
            (
                dt.datetime.now(dt.timezone.utc).isoformat(),
                rule_id,
                merchant_key,
                action,
                self._mask(actor),
                self._mask(reason),
                json.dumps(detail, ensure_ascii=False) if detail else None,
            ),
        )

    def _snapshot(self, c: sqlite3.Connection, rule_row: dict[str, Any], changed_by: str, reason: str) -> None:
        c.execute(
            "INSERT INTO learned_rule_versions (rule_id, version, snapshot_json, changed_by, reason, saved_at) VALUES (?,?,?,?,?,?)",
            (
                rule_row["rule_id"],
                rule_row["version"],
                json.dumps(rule_row, ensure_ascii=False),
                self._mask(changed_by),
                self._mask(reason),
                dt.datetime.now(dt.timezone.utc).isoformat(),
            ),
        )

    def _detect_and_mark_conflicts(self, c: sqlite3.Connection, rule_id: str, norm_pattern: str, cat: str | None, tx_type: str | None) -> list[str]:
        others = c.execute(
            "SELECT * FROM learned_rules WHERE rule_id != ? AND normalized_pattern = ? AND status IN ('active','conflict')",
            (rule_id, norm_pattern),
        ).fetchall()
        conflicts = []
        for o in others:
            if o["confirmed_category"] != cat or o["confirmed_transaction_type"] != tx_type:
                conflicts.append(o["rule_id"])
                existing_c = set(json.loads(o["conflict_with_json"] or "[]"))
                existing_c.add(rule_id)
                c.execute(
                    "UPDATE learned_rules SET status='conflict', conflict_with_json=?, updated_at=? WHERE rule_id=?",
                    (json.dumps(sorted(existing_c)), dt.datetime.now(dt.timezone.utc).isoformat(), o["rule_id"]),
                )
                self._audit(c, "CONFLICT_DETECTED", "learning_engine", f"Conflicts with {rule_id} on '{norm_pattern}'", rule_id=o["rule_id"], merchant_key=o["merchant_key"])
        return conflicts

    def learn_from_correction(
        self,
        source_transaction_id: str,
        original_description: str,
        confirmed_merchant: str,
        confirmed_category: str | None = None,
        confirmed_transaction_type: str | None = "expense",
        aliases: list[str] | None = None,
        is_recurring_identity: bool = False,
        match_type: str = "normalized_exact",
        matching_conditions: dict[str, Any] | None = None,
        priority: int = 100,
        confirmation_method: str = "human_telegram_confirmation",
        confirmed_by: str = "owner",
        reason: str = "Confirmed human correction",
    ) -> dict[str, Any]:
        if not confirmed_by.strip() or not source_transaction_id.strip():
            raise LearningError("source_transaction_id and confirmed_by are required for verified learning.")
        if match_type not in VALID_MATCH_TYPES:
            raise LearningError(f"Unsupported match_type '{match_type}'; allowed: {sorted(VALID_MATCH_TYPES)}")

        merch_clean = self._mask(confirmed_merchant)
        merch_key = normalize_text(merch_clean)
        if self._is_generic(merch_key):
            raise LearningError(f"Refusing to learn generic/processor descriptor '{merch_clean}'.")

        desc_masked = self._mask(original_description)
        norm_pattern = normalize_text(desc_masked) if match_type == "exact" else normalize_text(confirmed_merchant if not desc_masked else desc_masked)
        if self._is_generic(norm_pattern):
            # Fall back to normalized confirmed merchant if description was generic settlement label
            norm_pattern = merch_key
        if self._is_generic(norm_pattern):
            raise LearningError("No specific non-generic pattern available to learn safely.")

        canon_cat = None
        if confirmed_category is not None:
            canon_cat = _resolve_category_alias(confirmed_category)
            if not canon_cat or canon_cat not in APPROVED_CATEGORY_SET:
                raise LearningError(f"Category '{confirmed_category}' is not in the canonical 15 categories.")

        tx_type = (confirmed_transaction_type or "expense").strip().lower()
        if tx_type not in VALID_TX_TYPES:
            raise LearningError(f"Invalid transaction type '{tx_type}'.")
        if tx_type in RESTRICTED_TYPES and canon_cat is not None:
            raise LearningError(f"Non-expense type '{tx_type}' must not be assigned expense category '{canon_cat}'.")

        safe_aliases = sorted({
            normalize_text(self._mask(a))
            for a in (aliases or [])
            if a and not self._is_generic(normalize_text(self._mask(a)))
        })
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        rule_id = "lr-" + uuid.uuid4().hex[:10]
        conds = dict(matching_conditions or {})

        with self._conn() as c:
            # Upsert verified merchant memory
            m_row = c.execute("SELECT * FROM learned_merchants WHERE merchant_key=?", (merch_key,)).fetchone()
            if m_row:
                merged_aliases = sorted(set(json.loads(m_row["aliases_json"] or "[]")) | set(safe_aliases))
                c.execute(
                    """
                    UPDATE learned_merchants
                    SET canonical_name=?, aliases_json=?, default_category=COALESCE(?, default_category),
                        default_transaction_type=COALESCE(?, default_transaction_type),
                        is_recurring=MAX(is_recurring, ?), updated_at=?
                    WHERE merchant_key=?
                    """,
                    (merch_clean, json.dumps(merged_aliases, ensure_ascii=False), canon_cat, tx_type, int(is_recurring_identity), now, merch_key),
                )
            else:
                c.execute(
                    """
                    INSERT INTO learned_merchants (
                        merchant_key, canonical_name, aliases_json, default_category,
                        default_transaction_type, is_recurring, status, source_transaction_id,
                        confirmation_method, created_at, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (merch_key, merch_clean, json.dumps(safe_aliases, ensure_ascii=False), canon_cat, tx_type, int(is_recurring_identity), "active", source_transaction_id, confirmation_method, now, now),
                )

            conflicts = self._detect_and_mark_conflicts(c, rule_id, norm_pattern, canon_cat, tx_type)
            status = "conflict" if conflicts else "active"
            rule_obj = {
                "rule_id": rule_id,
                "version": 1,
                "merchant_key": merch_key,
                "original_description": desc_masked,
                "normalized_pattern": norm_pattern,
                "match_type": match_type,
                "confirmed_merchant": merch_clean,
                "confirmed_category": canon_cat,
                "confirmed_transaction_type": tx_type,
                "is_recurring_identity": int(is_recurring_identity),
                "matching_conditions_json": json.dumps(conds, ensure_ascii=False),
                "priority": int(priority),
                "status": status,
                "conflict_with_json": json.dumps(conflicts),
                "source_transaction_id": source_transaction_id,
                "confirmation_method": confirmation_method,
                "confirmed_by": self._mask(confirmed_by),
                "created_at": now,
                "updated_at": now,
            }
            c.execute(
                """
                INSERT INTO learned_rules (
                    rule_id, version, merchant_key, original_description, normalized_pattern,
                    match_type, confirmed_merchant, confirmed_category, confirmed_transaction_type,
                    is_recurring_identity, matching_conditions_json, priority, status,
                    conflict_with_json, source_transaction_id, confirmation_method, confirmed_by,
                    created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                tuple(rule_obj.values()),
            )
            self._snapshot(c, rule_obj, confirmed_by, reason)
            self._audit(c, "CREATED", confirmed_by, reason, rule_id=rule_id, merchant_key=merch_key, detail={"status": status, "conflicts": conflicts, "pattern": norm_pattern})
        return self.get_rule_detail(rule_id)

    def add_verified_alias(self, merchant_key: str, alias: str, actor: str, reason: str) -> dict[str, Any]:
        mk = normalize_text(merchant_key)
        al_norm = normalize_text(self._mask(alias))
        if self._is_generic(al_norm):
            raise LearningError(f"Refusing generic alias '{alias}'.")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            m = c.execute("SELECT * FROM learned_merchants WHERE merchant_key=?", (mk,)).fetchone()
            if not m:
                raise LearningError(f"Merchant '{merchant_key}' not found.")
            # Prevent silently merging a different merchant's verified alias
            for other in c.execute("SELECT merchant_key, aliases_json FROM learned_merchants WHERE merchant_key != ?", (mk,)).fetchall():
                if other["merchant_key"] == al_norm or al_norm in json.loads(other["aliases_json"] or "[]"):
                    raise LearningError(f"Alias '{alias}' already belongs to another verified merchant '{other['merchant_key']}'.")
            aliases = sorted(set(json.loads(m["aliases_json"] or "[]")) | {al_norm})
            c.execute("UPDATE learned_merchants SET aliases_json=?, updated_at=? WHERE merchant_key=?", (json.dumps(aliases), now, mk))
            self._audit(c, "ALIAS_ADDED", actor, reason, merchant_key=mk, detail={"alias": al_norm})
            return dict(c.execute("SELECT * FROM learned_merchants WHERE merchant_key=?", (mk,)).fetchone())

    def list_rules(self, merchant: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT * FROM learned_rules WHERE 1=1"
        params: list[Any] = []
        if merchant:
            mk = normalize_text(merchant)
            q += " AND (merchant_key LIKE ? OR LOWER(confirmed_merchant) LIKE ? OR normalized_pattern LIKE ?)"
            params.extend([f"%{mk}%", f"%{merchant.lower()}%", f"%{mk}%"])
        if status:
            q += " AND status=?"
            params.append(status)
        q += " ORDER BY priority DESC, updated_at DESC"
        with self._conn() as c:
            return [dict(r) for r in c.execute(q, params).fetchall()]

    def list_merchants(self) -> list[dict[str, Any]]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM learned_merchants ORDER BY canonical_name").fetchall()]

    def get_rule_detail(self, rule_id: str) -> dict[str, Any]:
        with self._conn() as c:
            row = c.execute("SELECT * FROM learned_rules WHERE rule_id=?", (rule_id,)).fetchone()
            if not row:
                raise LearningError(f"Rule '{rule_id}' not found.")
            versions = [dict(v) for v in c.execute("SELECT version, changed_by, reason, saved_at, snapshot_json FROM learned_rule_versions WHERE rule_id=? ORDER BY version", (rule_id,)).fetchall()]
            matches = [dict(m) for m in c.execute("SELECT * FROM learned_rule_matches WHERE rule_id=? ORDER BY match_id DESC LIMIT 50", (rule_id,)).fetchall()]
            return {"rule": dict(row), "versions": versions, "matches": matches}

    def update_rule(
        self,
        rule_id: str,
        actor: str,
        reason: str,
        confirmed_category: str | None = None,
        confirmed_merchant: str | None = None,
        confirmed_transaction_type: str | None = None,
        priority: int | None = None,
        matching_conditions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not reason.strip():
            raise LearningError("Rule modification requires a written reason.")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM learned_rules WHERE rule_id=?", (rule_id,)).fetchone()
            if not row:
                raise LearningError(f"Rule '{rule_id}' not found.")
            cur_obj = dict(row)
            if confirmed_category is not None:
                canon = _resolve_category_alias(confirmed_category)
                if not canon or canon not in APPROVED_CATEGORY_SET:
                    raise LearningError(f"Invalid category '{confirmed_category}'.")
                cur_obj["confirmed_category"] = canon
            if confirmed_merchant is not None:
                cm = self._mask(confirmed_merchant)
                if self._is_generic(normalize_text(cm)):
                    raise LearningError("Cannot set merchant to a generic descriptor.")
                cur_obj["confirmed_merchant"] = cm
                cur_obj["merchant_key"] = normalize_text(cm)
            if confirmed_transaction_type is not None:
                tt = confirmed_transaction_type.strip().lower()
                if tt not in VALID_TX_TYPES:
                    raise LearningError(f"Invalid transaction type '{tt}'.")
                cur_obj["confirmed_transaction_type"] = tt
            if priority is not None:
                cur_obj["priority"] = int(priority)
            if matching_conditions is not None:
                cur_obj["matching_conditions_json"] = json.dumps(matching_conditions, ensure_ascii=False)
            cur_obj["version"] = int(row["version"]) + 1
            cur_obj["updated_at"] = now
            c.execute(
                """
                UPDATE learned_rules
                SET version=?, merchant_key=?, confirmed_merchant=?, confirmed_category=?,
                    confirmed_transaction_type=?, priority=?, matching_conditions_json=?, updated_at=?
                WHERE rule_id=?
                """,
                (
                    cur_obj["version"], cur_obj["merchant_key"], cur_obj["confirmed_merchant"],
                    cur_obj["confirmed_category"], cur_obj["confirmed_transaction_type"],
                    cur_obj["priority"], cur_obj["matching_conditions_json"], now, rule_id,
                ),
            )
            self._snapshot(c, cur_obj, actor, reason)
            self._audit(c, "UPDATED", actor, reason, rule_id=rule_id, merchant_key=cur_obj["merchant_key"], detail={"new_version": cur_obj["version"]})
        return self.get_rule_detail(rule_id)

    def set_rule_status(self, rule_id: str, new_status: str, actor: str, reason: str) -> dict[str, Any]:
        if new_status not in VALID_RULE_STATUSES:
            raise LearningError(f"Invalid status '{new_status}'.")
        if not reason.strip():
            raise LearningError("Status change requires a reason.")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM learned_rules WHERE rule_id=?", (rule_id,)).fetchone()
            if not row:
                raise LearningError(f"Rule '{rule_id}' not found.")
            obj = dict(row)
            obj["status"] = new_status
            obj["version"] = int(row["version"]) + 1
            obj["updated_at"] = now
            c.execute("UPDATE learned_rules SET status=?, version=?, updated_at=? WHERE rule_id=?", (new_status, obj["version"], now, rule_id))
            self._snapshot(c, obj, actor, reason)
            self._audit(c, f"STATUS_{new_status.upper()}", actor, reason, rule_id=rule_id, merchant_key=obj["merchant_key"])
        return self.get_rule_detail(rule_id)

    def resolve_conflict(self, winning_rule_id: str, disable_rule_ids: list[str], actor: str, reason: str) -> dict[str, Any]:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            win = c.execute("SELECT * FROM learned_rules WHERE rule_id=?", (winning_rule_id,)).fetchone()
            if not win:
                raise LearningError(f"Winning rule '{winning_rule_id}' not found.")
            w_obj = dict(win)
            w_obj["status"] = "active"
            w_obj["conflict_with_json"] = "[]"
            w_obj["version"] = int(win["version"]) + 1
            w_obj["updated_at"] = now
            c.execute("UPDATE learned_rules SET status='active', conflict_with_json='[]', version=?, updated_at=? WHERE rule_id=?", (w_obj["version"], now, winning_rule_id))
            self._snapshot(c, w_obj, actor, f"Conflict resolved (winner): {reason}")
            for did in disable_rule_ids:
                lr = c.execute("SELECT * FROM learned_rules WHERE rule_id=?", (did,)).fetchone()
                if lr:
                    l_obj = dict(lr)
                    l_obj["status"] = "disabled"
                    l_obj["conflict_with_json"] = "[]"
                    l_obj["version"] = int(lr["version"]) + 1
                    l_obj["updated_at"] = now
                    c.execute("UPDATE learned_rules SET status='disabled', conflict_with_json='[]', version=?, updated_at=? WHERE rule_id=?", (l_obj["version"], now, did))
                    self._snapshot(c, l_obj, actor, f"Conflict resolved (disabled): {reason}")
            self._audit(c, "CONFLICT_RESOLVED", actor, reason, rule_id=winning_rule_id, detail={"disabled": disable_rule_ids})
        return self.get_rule_detail(winning_rule_id)

    def revert_rule(self, rule_id: str, target_version: int, actor: str, reason: str) -> dict[str, Any]:
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM learned_rules WHERE rule_id=?", (rule_id,)).fetchone()
            if not row:
                raise LearningError(f"Rule '{rule_id}' not found.")
            snap_row = c.execute("SELECT snapshot_json FROM learned_rule_versions WHERE rule_id=? AND version=?", (rule_id, int(target_version))).fetchone()
            if not snap_row:
                raise LearningError(f"Version {target_version} not found for rule '{rule_id}'.")
            target = json.loads(snap_row["snapshot_json"])
            new_ver = int(row["version"]) + 1
            target["version"] = new_ver
            target["updated_at"] = now
            c.execute(
                """
                UPDATE learned_rules
                SET version=?, merchant_key=?, confirmed_merchant=?, confirmed_category=?,
                    confirmed_transaction_type=?, priority=?, status=?, matching_conditions_json=?, updated_at=?
                WHERE rule_id=?
                """,
                (
                    new_ver, target["merchant_key"], target["confirmed_merchant"], target["confirmed_category"],
                    target["confirmed_transaction_type"], target["priority"], target["status"],
                    target["matching_conditions_json"], now, rule_id,
                ),
            )
            self._snapshot(c, target, actor, f"Reverted to v{target_version}: {reason}")
            self._audit(c, "REVERTED", actor, reason, rule_id=rule_id, merchant_key=target["merchant_key"], detail={"target_version": target_version, "new_version": new_ver})
        return self.get_rule_detail(rule_id)

    def _matches_rule(self, tx: dict[str, Any], rule: dict[str, Any], aliases_by_mk: dict[str, set[str]]) -> bool:
        desc_n = normalize_text(self._mask(tx.get("description") or ""))
        cp_n = normalize_text(self._mask(tx.get("counterparty_name") or ""))
        merch_n = normalize_text(self._mask(tx.get("extracted_merchant") or ""))
        candidates = {c for c in (desc_n, cp_n, merch_n) if c}
        # Also allow prefix before '//' for card descriptions
        if "//" in (tx.get("description") or ""):
            prefix = normalize_text(self._mask(str(tx["description"]).split("//", 1)[0]))
            if prefix:
                candidates.add(prefix)

        # Optional amount/direction conditions
        conds = json.loads(rule.get("matching_conditions_json") or "{}")
        if conds.get("direction") and conds["direction"] != tx.get("payment_direction"):
            return False
        amt = abs(float(tx.get("amount") or 0.0))
        if conds.get("min_amount") is not None and amt < float(conds["min_amount"]):
            return False
        if conds.get("max_amount") is not None and amt > float(conds["max_amount"]):
            return False

        pat = rule["normalized_pattern"]
        mt = rule["match_type"]
        if mt in {"exact", "normalized_exact"}:
            return pat in candidates
        if mt == "alias_exact":
            allowed = aliases_by_mk.get(rule["merchant_key"], set()) | {rule["merchant_key"], pat}
            return bool(candidates & allowed)
        return False

    def apply_verified_rules(self, tx: dict[str, Any], record_match: bool = True) -> dict[str, Any]:
        """Apply verified deterministic rules to a future transaction (NEVER historical retroactive rewrite)."""
        tx_id = str(tx.get("source_record_id") or tx.get("id") or "unknown")
        # Hard safety holds: never auto-classify restricted/unsafe transactions
        holds: list[str] = []
        if tx.get("duplicate_status") not in {None, "", "unique"}:
            holds.append(f"duplicate:{tx.get('duplicate_status')}")
        if tx.get("warnings"):
            holds.append("warnings_present")
        if abs(float(tx.get("amount") or 0.0)) >= HIGH_VALUE_THRESHOLD_EUR:
            holds.append("high_value")
        if tx.get("engine_transaction_type") in RESTRICTED_TYPES or tx.get("payment_direction") == "credit":
            holds.append("restricted_flow_or_credit")

        with self._conn() as c:
            rules = [dict(r) for r in c.execute("SELECT * FROM learned_rules WHERE status IN ('active','conflict') ORDER BY priority DESC, version DESC").fetchall()]
            merchants = c.execute("SELECT merchant_key, aliases_json FROM learned_merchants WHERE status='active'").fetchall()
            aliases_by_mk = {m["merchant_key"]: set(json.loads(m["aliases_json"] or "[]")) for m in merchants}

            hits = [r for r in rules if self._matches_rule(tx, r, aliases_by_mk)]
            if not hits:
                return {"matched": False, "applied": False, "outcome": "send_to_review", "reason": "no_verified_rule_match"}
            if any(h["status"] == "conflict" for h in hits):
                return {"matched": True, "applied": False, "outcome": "send_to_review", "reason": "conflicting_rules_active", "candidate_rule_ids": [h["rule_id"] for h in hits]}
            distinct_decisions = {(h["confirmed_category"], h["confirmed_transaction_type"]) for h in hits}
            if len(distinct_decisions) > 1:
                return {"matched": True, "applied": False, "outcome": "send_to_review", "reason": "multiple_rules_disagree", "candidate_rule_ids": [h["rule_id"] for h in hits]}
            if holds:
                return {"matched": True, "applied": False, "outcome": "send_to_review", "reason": f"safety_holds:{','.join(holds)}", "rule_id": hits[0]["rule_id"]}

            chosen = hits[0]
            if record_match:
                c.execute(
                    "INSERT INTO learned_rule_matches (matched_at, rule_id, rule_version, transaction_id, applied, outcome, reason) VALUES (?,?,?,?,?,?,?)",
                    (dt.datetime.now(dt.timezone.utc).isoformat(), chosen["rule_id"], chosen["version"], tx_id, 1, "applied_verified_rule", "Exact unambiguous verified match"),
                )
            return {
                "matched": True,
                "applied": True,
                "outcome": "classified_by_verified_rule",
                "rule_id": chosen["rule_id"],
                "rule_version": chosen["version"],
                "merchant": chosen["confirmed_merchant"],
                "category": chosen["confirmed_category"],
                "transaction_type": chosen["confirmed_transaction_type"],
                "is_recurring_identity": bool(chosen["is_recurring_identity"]),
                "source_transaction_id": chosen["source_transaction_id"],
            }

    def get_audit_trail(self, rule_id: str | None = None) -> list[dict[str, Any]]:
        with self._conn() as c:
            if rule_id:
                rows = c.execute("SELECT * FROM learned_rule_audit WHERE rule_id=? ORDER BY audit_id DESC", (rule_id,)).fetchall()
            else:
                rows = c.execute("SELECT * FROM learned_rule_audit ORDER BY audit_id DESC LIMIT 200").fetchall()
            return [dict(r) for r in rows]
