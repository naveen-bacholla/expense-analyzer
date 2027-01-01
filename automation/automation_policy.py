"""Phase S — Configurable limited automation layer (STRICTLY DISABLED / DRY-RUN DEFAULT).

Never modifies production n8n tables or transactions. Evaluates strict eligibility rules,
enforces a global kill switch, adjustable daily cap, audit logging, and dry-run rollback.
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.policies.taxonomy import APPROVED_CATEGORY_SET

DEFAULT_CONFIG_PATH = ROOT / "automation" / "automation_config.json"
DEFAULT_AUDIT_LOG = ROOT / "automation" / "logs" / "automation_audit.jsonl"

DEFAULT_CONFIG: dict[str, Any] = {
    "policy_version": "phase_s_v1",
    "enabled": False,
    "mode": "dry_run",
    "global_kill_switch": True,
    "require_phase_q_gate_passed": True,
    "require_phase_r_pilot_approved": True,
    "max_auto_actions_per_day": 10,
    "max_amount_eur": 50.0,
    "approved_categories": [],
    "approved_transaction_types": [],
    "allow_auto_exclusions": False,
    "allow_duplicate_auto_merge": False,
    "require_duplicate_status": "unique",
    "require_merchant_verified": True,
    "require_zero_warnings": True,
    "confidence_scoring_enabled": False,
    "notes": "DISABLED/DRY-RUN by default. Explicit human approval and passed Phase Q/R gates required before adding approved_categories/types or turning off global_kill_switch.",
}


class AutomationPolicyEngine:
    def __init__(self, config_path: Path = DEFAULT_CONFIG_PATH, audit_log: Path = DEFAULT_AUDIT_LOG) -> None:
        self.config_path = Path(config_path)
        self.audit_log = Path(audit_log)
        self.audit_log.parent.mkdir(parents=True, exist_ok=True)
        self.config = json.loads(self.config_path.read_text(encoding="utf-8")) if self.config_path.is_file() else dict(DEFAULT_CONFIG)

    def _append_audit(self, event: dict[str, Any]) -> None:
        event["logged_at_utc"] = dt.datetime.now(dt.timezone.utc).isoformat()
        with self.audit_log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")

    def _today_applied_count(self, day_utc: str) -> int:
        if not self.audit_log.is_file():
            return 0
        applied = set()
        reversed_ids = set()
        for line in self.audit_log.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            ev = json.loads(line)
            if ev.get("day_utc") != day_utc:
                continue
            if ev.get("action") in {"DRY_RUN_WOULD_APPLY", "LIVE_APPLIED"}:
                applied.add(ev.get("source_record_id"))
            elif ev.get("action") == "ROLLED_BACK":
                reversed_ids.add(ev.get("source_record_id"))
        return len(applied - reversed_ids)

    def evaluate_candidate(
        self,
        tx: dict[str, Any],
        suggestion: dict[str, Any],
        phase_q_gate_state: str,
        phase_r_approved: bool = False,
        day_utc: str | None = None,
    ) -> dict[str, Any]:
        cfg = self.config
        day = day_utc or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
        srid = str(tx.get("source_record_id") or "")
        reasons: list[str] = []

        # Hard global safety switches
        if cfg.get("global_kill_switch", True):
            reasons.append("global_kill_switch_active")
        if not cfg.get("enabled", False):
            reasons.append("automation_disabled")
        if cfg.get("require_phase_q_gate_passed", True) and phase_q_gate_state != "READY_FOR_PHASE_Q_EVALUATION":
            reasons.append(f"phase_q_gate_not_ready:{phase_q_gate_state}")
        if cfg.get("require_phase_r_pilot_approved", True) and not phase_r_approved:
            reasons.append("phase_r_pilot_not_approved")

        # Strict allowlists (empty by default!)
        cat = suggestion.get("proposed_category")
        tx_type = suggestion.get("engine_transaction_type")
        approved_cats = set(cfg.get("approved_categories", [])) & APPROVED_CATEGORY_SET
        approved_types = set(cfg.get("approved_transaction_types", []))
        if cat not in approved_cats:
            reasons.append(f"category_not_in_allowlist:{cat or '(none)'}")
        if tx_type not in approved_types:
            reasons.append(f"type_not_in_allowlist:{tx_type or '(none)'}")

        # No automatic exclusions
        rec = suggestion.get("recommendation")
        if rec == "exclude_non_expense" and not cfg.get("allow_auto_exclusions", False):
            reasons.append("auto_exclusion_forbidden")
        if rec != "accept_suggestion":
            reasons.append(f"recommendation_not_accept:{rec}")

        # Duplicate, merchant, warning & amount guards
        dup_status = suggestion.get("duplicate_status")
        if dup_status != cfg.get("require_duplicate_status", "unique"):
            reasons.append(f"duplicate_guard:{dup_status}")
        if cfg.get("require_merchant_verified", True) and suggestion.get("merchant_status") not in {
            "resolved_exact", "resolved_alias", "resolved_via_processor"
        }:
            reasons.append(f"merchant_not_verified:{suggestion.get('merchant_status')}")
        if cfg.get("require_zero_warnings", True) and suggestion.get("warnings"):
            reasons.append(f"warnings_present:{len(suggestion.get('warnings'))}")
        amt = abs(float(tx.get("amount") or 0.0))
        if amt > float(cfg.get("max_amount_eur", 50.0)):
            reasons.append(f"amount_exceeds_limit:{amt:.2f}")

        # Daily limit
        used_today = self._today_applied_count(day)
        cap = int(cfg.get("max_auto_actions_per_day", 10))
        if used_today >= cap:
            reasons.append(f"daily_limit_reached:{used_today}/{cap}")

        eligible = len(reasons) == 0
        # Even if eligible in dry-run, NEVER mutate production!
        if eligible and cfg.get("mode", "dry_run") == "dry_run":
            action = "DRY_RUN_WOULD_APPLY"
        elif eligible:
            # Explicit live mode blocked until human integration approval
            action = "BLOCKED_LIVE_INTEGRATION_NOT_APPROVED"
            reasons.append("live_write_adapter_not_enabled")
        else:
            action = "BLOCKED_BY_POLICY"

        decision = {
            "source_record_id": srid,
            "day_utc": day,
            "action": action,
            "eligible_if_live_enabled": eligible,
            "mode": cfg.get("mode", "dry_run"),
            "writes_to_production": False,
            "reasons": reasons,
            "proposed_category": cat,
            "proposed_type": tx_type,
        }
        self._append_audit(decision)
        return decision

    def rollback_action(self, source_record_id: str, actor: str, reason: str, day_utc: str | None = None) -> dict[str, Any]:
        ev = {
            "source_record_id": source_record_id,
            "day_utc": day_utc or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"),
            "action": "ROLLED_BACK",
            "actor": actor,
            "reason": reason,
            "writes_to_production": False,
        }
        self._append_audit(ev)
        return ev

    def set_kill_switch(self, active: bool, actor: str, reason: str) -> None:
        self.config["global_kill_switch"] = bool(active)
        if active:
            self.config["enabled"] = False
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(self.config, indent=2) + "\n", encoding="utf-8")
        self._append_audit({
            "action": "KILL_SWITCH_CHANGED",
            "global_kill_switch": bool(active),
            "enabled": self.config["enabled"],
            "actor": actor,
            "reason": reason,
        })

    _SAFE_OPERATIONAL_ACTIONS = frozenset({
        "auto_ingestion", "auto_normalization", "auto_duplicate_detection",
        "auto_shadow_analysis", "auto_review_queue", "auto_budget_monitoring",
        "auto_budget_alerts", "auto_scheduled_reports", "auto_backup_and_checks",
        "auto_retry_recovery",
    })
    _PROHIBITED_FINANCIAL_ACTIONS = frozenset({
        "auto_categorize", "auto_exclude_non_expense", "auto_merge_duplicates",
        "auto_confidence_scoring", "auto_approve_ambiguous",
    })

    def is_action_permitted(self, action_name: str) -> dict[str, Any]:
        cfg = self.config
        controls = cfg.get("per_action_controls") or {}
        if action_name in self._PROHIBITED_FINANCIAL_ACTIONS:
            blocked = bool(cfg.get("financial_decision_kill_switch", True) or cfg.get("global_kill_switch", True) or not cfg.get("enabled", False) or not controls.get(action_name, False))
            return {"action": action_name, "tier": "financial_decision", "permitted": not blocked, "reason": "financial_decision_kill_switch_active" if blocked else "explicitly_enabled"}
        if action_name in self._SAFE_OPERATIONAL_ACTIONS:
            ok = bool(cfg.get("operational_automation_enabled", False) and not cfg.get("emergency_operational_stop", False) and controls.get(action_name, False))
            return {"action": action_name, "tier": "safe_operational", "permitted": ok, "reason": "approved_safe_operation" if ok else "operational_stop_or_disabled"}
        return {"action": action_name, "tier": "unknown", "permitted": False, "reason": "default_deny_unlisted_action"}
