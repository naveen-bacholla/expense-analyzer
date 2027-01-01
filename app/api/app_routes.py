"""Private FastAPI routes for the unified Expense Manager application layer.

All routes require the existing X-API-Key header and remain on the private nti-private network.
No route directly mutates production n8n Data Tables.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.api.auth import verify_api_key
from app.services.app_ledger import AppLedgerStore
from app.services.learning_engine import LearningEngine, LearningError
from app.services.insights_engine import compute_financial_insights
from app.services.recurring_engine import RecurringEngine
from app.services.bank_sessions import BankSessionStore
from app.services.notification_hub import NotificationHub
from app.services.assistant_qa import answer_financial_question
from app.services.expense_app import (
    BudgetStore,
    DEFAULT_STATE_DB,
    build_report,
    compute_budget_report,
    render_telegram_screen,
    validate_manual_entry,
)

router = APIRouter(prefix="/v1/app", tags=["expense-app"], dependencies=[Depends(verify_api_key)])




def _learning_engine(request: Request) -> LearningEngine:
    le = getattr(request.app.state, "learning_engine", None)
    if le is None:
        le = LearningEngine(DEFAULT_STATE_DB, own_aliases=_own_aliases(request))
        request.app.state.learning_engine = le
    return le


def _bank_session_store(request: Request) -> BankSessionStore:
    store = getattr(request.app.state, "bank_session_store", None)
    if store is None:
        hub = getattr(request.app.state, "notification_hub", None)
        db = getattr(request.app.state, "app_state_db", None) or (hub.db_path if hub is not None else DEFAULT_STATE_DB)
        store = BankSessionStore(db)
        request.app.state.bank_session_store = store
    return store


def _notif_hub(request: Request) -> NotificationHub:
    nh = getattr(request.app.state, 'notification_hub', None)
    if nh is None:
        nh = NotificationHub(DEFAULT_STATE_DB)
        request.app.state.notification_hub = nh
    return nh


def _recurring_engine(request: Request) -> RecurringEngine:
    re_ = getattr(request.app.state, "recurring_engine", None)
    if re_ is None:
        re_ = RecurringEngine(DEFAULT_STATE_DB)
        request.app.state.recurring_engine = re_
    return re_

def _ledger_store(request: Request) -> AppLedgerStore:
    st = getattr(request.app.state, "ledger_store", None)
    if st is None:
        st = AppLedgerStore(DEFAULT_STATE_DB, own_aliases=_own_aliases(request))
        request.app.state.ledger_store = st
    return st


def _merge_with_manual(request: Request, supplied: list[dict[str, Any]]) -> list[dict[str, Any]]:
    manual = _ledger_store(request).list_active_as_transactions()
    seen = {str(x.get("source_record_id") or "") for x in supplied}
    return list(supplied) + [m for m in manual if m["source_record_id"] not in seen]

def _budget_store(request: Request) -> BudgetStore:
    store = getattr(request.app.state, "budget_store", None)
    if store is None:
        store = BudgetStore(DEFAULT_STATE_DB)
        request.app.state.budget_store = store
    return store


def _budgets_for_snapshot(request: Request, body: "TxSnapshotRequest") -> dict[str, Any]:
    """Use n8n settings as the source of truth and mirror them for other app reports."""
    import math

    store = _budget_store(request)
    current = store.get_all()
    supplied = body.budget_settings
    if not supplied:
        return current

    def positive(key: str, fallback: float) -> float:
        try:
            value = float(supplied.get(key))
            return value if math.isfinite(value) and value > 0 else float(fallback)
        except (TypeError, ValueError):
            return float(fallback)

    for scope in ("weekly", "monthly"):
        old = current[scope]
        limit = positive(scope + "_budget_limit", old["limit_eur"])
        warn = positive("budget_warn_pct", old["warn_pct"])
        critical = positive("budget_critical_pct", old["critical_pct"])
        if (limit, warn, critical) != (old["limit_eur"], old["warn_pct"], old["critical_pct"]):
            store.set_budget(scope, limit, warn, critical)
    result = store.get_all()
    result["refund_mode"] = str(supplied.get("refund_mode") or "separate").lower()
    return result


def _own_aliases(request: Request) -> list[str]:
    repo = getattr(request.app.state, "repository", None)
    return repo.get_own_account_aliases() if repo is not None else []


def _pilot_mgr(request: Request):
    mgr = getattr(request.app.state, "pilot_manager", None)
    if mgr is None:
        import sys
        pdir = Path("/app/pilot")
        if pdir.is_dir() and str(pdir) not in sys.path:
            sys.path.insert(0, str(pdir))
        from pilot_manager import PilotManager
        mgr = PilotManager(db_path=Path("/app/app_state/pilot_ledger.sqlite"), own_aliases=_own_aliases(request))
        request.app.state.pilot_manager = mgr
    return mgr


def _auto_engine(request: Request):
    eng = getattr(request.app.state, "automation_engine", None)
    if eng is None:
        import sys
        adir = Path("/app/automation")
        if adir.is_dir() and str(adir) not in sys.path:
            sys.path.insert(0, str(adir))
        from automation_policy import AutomationPolicyEngine
        eng = AutomationPolicyEngine(
            config_path=Path("/app/automation/automation_config.json"),
            audit_log=Path("/app/app_state/automation_audit.jsonl"),
        )
        request.app.state.automation_engine = eng
    return eng


class BudgetUpdateRequest(BaseModel):
    scope: str = Field(..., pattern="^(weekly|monthly|category)$")
    limit_eur: float = Field(..., ge=0, le=100000)
    warn_pct: float = Field(default=80.0, ge=1, le=200)
    critical_pct: float = Field(default=100.0, ge=1, le=200)
    category: str | None = None


class TxSnapshotRequest(BaseModel):
    budget_settings: dict[str, Any] | None = None
    transactions: list[dict[str, Any]] = Field(default_factory=list, max_length=5000)
    reference_date: str | None = None
    screen: str | None = None


class ManualEntryRequest(BaseModel):
    kind: str = Field(..., pattern="^(expense|income)$")
    amount: float = Field(..., gt=0, le=1_000_000)
    text: str = Field(..., max_length=300)
    category: str | None = None
    date_iso: str | None = None


class PilotSubmitRequest(BaseModel):
    source_record_id: str
    original_transaction: dict[str, Any]
    engine_suggestion: dict[str, Any]
    evidence: list[dict[str, Any]] = Field(default_factory=list)


class PilotDecisionRequest(BaseModel):
    source_record_id: str
    reviewer: str
    tx_type: str
    category: str | None = None
    merchant: str | None = None
    reason: str
    override_safety_holds: bool = False


class PilotReverseRequest(BaseModel):
    source_record_id: str
    reviewer: str
    reason: str


class EmergencyStopRequest(BaseModel):
    actor: str
    reason: str


class AutomationEvalRequest(BaseModel):
    transaction: dict[str, Any]
    suggestion: dict[str, Any]
    phase_q_gate_state: str = "INSUFFICIENT_EVIDENCE"
    phase_r_approved: bool = False


def _split_store(request: Request):
    from app.services.split_store import SplitStore
    store = getattr(request.app.state, "split_store", None)
    if store is None:
        hub = getattr(request.app.state, "notification_hub", None)
        db = getattr(request.app.state, "app_state_db", None) or (hub.db_path if hub is not None else DEFAULT_STATE_DB)
        store = SplitStore(db)
        request.app.state.split_store = store
    return store


class SplitSnapshotRequest(BaseModel):
    chat_id: str | None = None


class SplitFriendRequest(BaseModel):
    name: str


class SplitSaveRequest(BaseModel):
    transaction_id: int
    full_amount: float
    mode: str
    friend_ids: list[int] = Field(default_factory=list)
    shares: list[dict[str, Any]] = Field(default_factory=list)


class SplitSettleRequest(BaseModel):
    friend_id: int
    split_id: int | None = None
    undo: bool = False


class SplitRemoveRequest(BaseModel):
    transaction_id: int


class SplitSessionRequest(BaseModel):
    chat_id: str
    state: dict[str, Any] | None = None


@router.post("/splits/snapshot")
def splits_snapshot(body: SplitSnapshotRequest, request: Request) -> dict[str, Any]:
    return _split_store(request).snapshot(body.chat_id)


@router.post("/splits/friends")
def splits_add_friend(body: SplitFriendRequest, request: Request) -> dict[str, Any]:
    from app.services.split_store import SplitError
    try:
        return _split_store(request).add_friend(body.name)
    except SplitError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.post("/splits/save")
def splits_save(body: SplitSaveRequest, request: Request) -> dict[str, Any]:
    from app.services.split_store import SplitError
    try:
        return _split_store(request).save_split(body.transaction_id, body.full_amount, body.mode, body.friend_ids, body.shares)
    except SplitError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.post("/splits/remove")
def splits_remove(body: SplitRemoveRequest, request: Request) -> dict[str, Any]:
    return {"removed": _split_store(request).remove_split(body.transaction_id)}


@router.post("/splits/settle")
def splits_settle(body: SplitSettleRequest, request: Request) -> dict[str, Any]:
    return {"updated": _split_store(request).settle(body.friend_id, body.split_id, body.undo)}


@router.post("/splits/session")
def splits_session(body: SplitSessionRequest, request: Request) -> dict[str, Any]:
    _split_store(request).set_session(body.chat_id, body.state)
    return {"ok": True}


class SplitActRequest(BaseModel):
    chat_id: str | None = None
    ops: list[dict[str, Any]] = Field(default_factory=list, max_length=20)


@router.post("/splits/act")
def splits_act(body: SplitActRequest, request: Request) -> dict[str, Any]:
    """Apply split-flow operations in order and return the fresh snapshot.

    Validation problems are returned as {"ok": false, "error": ...} (HTTP 200) so the
    Telegram workflow can explain them to the user instead of failing.
    """
    from app.services.split_store import SplitError
    store = _split_store(request)
    results: list[dict[str, Any]] = []
    try:
        for op in body.ops:
            kind = str(op.get("op") or "")
            if kind == "add_friend":
                results.append(store.add_friend(str(op.get("name") or "")))
            elif kind == "save":
                results.append(store.save_split(op.get("transaction_id"), op.get("full_amount"), op.get("mode"),
                                                op.get("friend_ids") or [], op.get("shares") or []))
            elif kind == "remove":
                results.append({"removed": store.remove_split(op.get("transaction_id"))})
            elif kind == "settle":
                results.append({"updated": store.settle(op.get("friend_id"), op.get("split_id"), bool(op.get("undo")))})
            elif kind == "add_friend_select":
                fr = store.add_friend(str(op.get("name") or ""))
                sel = [int(x) for x in (op.get("selected") or [])]
                if int(fr["friend_id"]) not in sel:
                    sel.append(int(fr["friend_id"]))
                store.set_session(str(body.chat_id or ""), {"step": "pick", "tx_id": int(op.get("tx_id")), "selected": sel})
                results.append(fr)
            elif kind == "session":
                store.set_session(str(op.get("chat_id") or body.chat_id or ""), op.get("state"))
                results.append({"ok": True})
            else:
                raise SplitError("Unknown split operation.")
    except (SplitError, TypeError, ValueError) as e:
        snap = store.snapshot(body.chat_id)
        snap.update({"ok": False, "error": str(e), "results": results})
        return snap
    snap = store.snapshot(body.chat_id)
    snap.update({"ok": True, "results": results})
    return snap


def _review_store(request: Request):
    from app.services.review_queue import ReviewQueueStore
    store = getattr(request.app.state, "review_store", None)
    if store is None:
        hub = getattr(request.app.state, "notification_hub", None)
        db = getattr(request.app.state, "app_state_db", None) or (hub.db_path if hub is not None else DEFAULT_STATE_DB)
        store = ReviewQueueStore(db)
        request.app.state.review_store = store
    return store


class ReviewEnqueueRequest(BaseModel):
    items: list[dict[str, Any]] = Field(default_factory=list, max_length=2000)
    bulk: bool = False


class ReviewResolveRequest(BaseModel):
    transaction_id: int | None = None
    outcome: str = "done"


class ReviewRequeueRequest(BaseModel):
    transaction_ids: list[int] | None = None


@router.post("/review-queue/enqueue")
def review_enqueue(body: ReviewEnqueueRequest, request: Request) -> dict[str, Any]:
    return _review_store(request).enqueue(body.items, body.bulk)


class ReviewStartRequest(BaseModel):
    requeue_skipped: bool = False
    pending_ids: list[int] | None = None


@router.post("/review-queue/start")
def review_start(request: Request, body: ReviewStartRequest | None = None) -> dict[str, Any]:
    store = _review_store(request)
    if body is not None and body.requeue_skipped:
        st = store.status()
        if st["active_tx_id"] is None:
            store.requeue_skipped()
            if body.pending_ids:
                store.requeue_skipped(body.pending_ids)
    return store.start()


@router.post("/review-queue/resolve")
def review_resolve(body: ReviewResolveRequest, request: Request) -> dict[str, Any]:
    return _review_store(request).resolve(body.transaction_id, body.outcome)


@router.post("/review-queue/requeue")
def review_requeue(body: ReviewRequeueRequest, request: Request) -> dict[str, Any]:
    return _review_store(request).requeue_skipped(body.transaction_ids)


@router.get("/review-queue/status")
def review_status(request: Request) -> dict[str, Any]:
    return _review_store(request).status()


@router.get("/budgets")
def get_budgets(request: Request) -> dict[str, Any]:
    return _budget_store(request).get_all()


@router.put("/budgets")
def update_budget(body: BudgetUpdateRequest, request: Request) -> dict[str, Any]:
    try:
        return _budget_store(request).set_budget(body.scope, body.limit_eur, body.warn_pct, body.critical_pct, body.category)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/budgets/status")
def budget_status(body: TxSnapshotRequest, request: Request) -> dict[str, Any]:
    return compute_budget_report(_merge_with_manual(request, body.transactions), _budget_store(request).get_all(), body.reference_date)


@router.post("/reports/{period}")
def get_report(period: str, body: TxSnapshotRequest, request: Request) -> dict[str, Any]:
    try:
        return build_report(period, _merge_with_manual(request, body.transactions), _budget_store(request).get_all(), body.reference_date, _own_aliases(request))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/dashboard")
def get_dashboard(body: TxSnapshotRequest, request: Request) -> dict[str, Any]:
    eng = _auto_engine(request)
    return render_telegram_screen("dashboard", _merge_with_manual(request, body.transactions), _budget_store(request).get_all(), eng.config, body.reference_date, _own_aliases(request))


class DashboardChartRequest(BaseModel):
    transactions: list[dict[str, Any]] = Field(default_factory=list, max_length=5000)
    settings: dict[str, Any] = Field(default_factory=dict)
    reference_date: str | None = None


@router.post("/dashboard/chart.png")
def dashboard_chart_png(body: DashboardChartRequest, request: Request) -> Response:
    """Render the Telegram dashboard chart PNG from the caller's transaction snapshot.

    Budget limits come from the caller's settings (weekly_budget_limit / monthly_budget_limit),
    falling back to the app budget store, then to the text-dashboard defaults.
    """
    from app.services.dashboard_chart import render_dashboard_png

    settings = dict(body.settings or {})
    if not settings.get("weekly_budget_limit") or not settings.get("monthly_budget_limit"):
        try:
            stored = _budget_store(request).get_all()
            if not settings.get("weekly_budget_limit"):
                settings["weekly_budget_limit"] = stored["weekly"]["limit_eur"]
            if not settings.get("monthly_budget_limit"):
                settings["monthly_budget_limit"] = stored["monthly"]["limit_eur"]
        except Exception:
            pass
    ref = body.reference_date
    if ref:
        try:
            dt.date.fromisoformat(ref[:10])
        except ValueError:
            raise HTTPException(status_code=400, detail="reference_date must be YYYY-MM-DD")
    png = render_dashboard_png(body.transactions, settings, ref)
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.post("/telegram/render")
def telegram_render(body: TxSnapshotRequest, request: Request) -> dict[str, Any]:
    eng = _auto_engine(request)
    return render_telegram_screen(body.screen or "help", body.transactions, _budget_store(request).get_all(), eng.config, body.reference_date, _own_aliases(request))


@router.post("/manual/validate")
def manual_validate(body: ManualEntryRequest) -> dict[str, Any]:
    try:
        return validate_manual_entry(body.kind, body.amount, body.text, body.category, body.date_iso)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/review/submit")
def review_submit(body: PilotSubmitRequest, request: Request) -> dict[str, Any]:
    try:
        return _pilot_mgr(request).submit_proposal(body.source_record_id, body.original_transaction, body.engine_suggestion, body.evidence)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/review/approve")
def review_approve(body: PilotDecisionRequest, request: Request) -> dict[str, Any]:
    try:
        return _pilot_mgr(request).approve(body.source_record_id, body.reviewer, body.tx_type, body.category, body.merchant, body.reason, body.override_safety_holds)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/review/correct")
def review_correct(body: PilotDecisionRequest, request: Request) -> dict[str, Any]:
    try:
        return _pilot_mgr(request).correct(body.source_record_id, body.reviewer, body.tx_type, body.category, body.merchant, body.reason)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/review/reverse")
def review_reverse(body: PilotReverseRequest, request: Request) -> dict[str, Any]:
    try:
        return _pilot_mgr(request).reverse(body.source_record_id, body.reviewer, body.reason)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/review/audit")
def review_audit(request: Request, source_record_id: str | None = None) -> dict[str, Any]:
    mgr = _pilot_mgr(request)
    return {"emergency_stopped": mgr.is_emergency_stopped(), "events": mgr.get_audit_trail(source_record_id)}


@router.post("/review/emergency-stop")
def review_emergency_stop(body: EmergencyStopRequest, request: Request) -> dict[str, Any]:
    mgr = _pilot_mgr(request)
    mgr.emergency_stop(body.actor, body.reason)
    return {"emergency_stopped": True}


@router.post("/review/resume")
def review_resume(body: EmergencyStopRequest, request: Request) -> dict[str, Any]:
    mgr = _pilot_mgr(request)
    try:
        mgr.resume(body.actor, body.reason)
        return {"emergency_stopped": False}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/automation/status")
def automation_status(request: Request) -> dict[str, Any]:
    eng = _auto_engine(request)
    return {"config": eng.config, "writes_to_production": False}


@router.post("/automation/evaluate")
def automation_evaluate(body: AutomationEvalRequest, request: Request) -> dict[str, Any]:
    return _auto_engine(request).evaluate_candidate(body.transaction, body.suggestion, body.phase_q_gate_state, body.phase_r_approved)


class LedgerManualCreate(BaseModel):
    kind: str = Field(..., pattern="^(expense|income)$")
    amount: float = Field(..., gt=0, le=1_000_000)
    text: str = Field(..., max_length=300)
    category: str | None = None
    date_iso: str | None = None
    idempotency_key: str | None = None
    actor: str = "owner"


class LedgerManualCorrect(BaseModel):
    category: str | None = None
    note: str | None = None
    actor: str = "owner"
    reason: str


class LedgerManualReverse(BaseModel):
    actor: str = "owner"
    reason: str


class JobEnqueueRequest(BaseModel):
    job_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str
    max_attempts: int = Field(default=5, ge=1, le=10)


class JobFailRequest(BaseModel):
    error_message: str
    base_backoff_sec: int = Field(default=30, ge=1, le=300)


class PilotFlagDupRequest(BaseModel):
    source_record_id: str
    reviewer: str
    partner_id: str | None = None
    reason: str


@router.post("/ledger/manual")
def ledger_add_manual(body: LedgerManualCreate, request: Request) -> dict[str, Any]:
    try:
        return _ledger_store(request).add_manual_entry(
            body.kind, body.amount, body.text, body.category, body.date_iso, body.idempotency_key, body.actor
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/ledger/manual")
def ledger_list_manual(request: Request) -> dict[str, Any]:
    return _ledger_store(request).list_all()


@router.put("/ledger/manual/{entry_id}")
def ledger_correct_manual(entry_id: int, body: LedgerManualCorrect, request: Request) -> dict[str, Any]:
    try:
        return _ledger_store(request).correct_entry(entry_id, body.category, body.note, body.actor, body.reason)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/ledger/manual/{entry_id}/reverse")
def ledger_reverse_manual(entry_id: int, body: LedgerManualReverse, request: Request) -> dict[str, Any]:
    try:
        return _ledger_store(request).reverse_entry(entry_id, body.actor, body.reason)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/jobs/enqueue")
def job_enqueue(body: JobEnqueueRequest, request: Request) -> dict[str, Any]:
    return _ledger_store(request).enqueue_job(body.job_type, body.payload, body.idempotency_key, body.max_attempts)


@router.get("/jobs")
def job_list(request: Request) -> dict[str, Any]:
    return {"jobs": _ledger_store(request).list_jobs()}


@router.post("/jobs/{job_id}/fail")
def job_fail(job_id: int, body: JobFailRequest, request: Request) -> dict[str, Any]:
    try:
        return _ledger_store(request).record_job_failure(job_id, body.error_message, body.base_backoff_sec)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/jobs/{job_id}/complete")
def job_complete(job_id: int, request: Request) -> dict[str, Any]:
    try:
        return _ledger_store(request).complete_job(job_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/review/reject")
def review_reject(body: PilotReverseRequest, request: Request) -> dict[str, Any]:
    try:
        return _pilot_mgr(request).reject(body.source_record_id, body.reviewer, body.reason)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/review/flag-duplicate")
def review_flag_duplicate(body: PilotFlagDupRequest, request: Request) -> dict[str, Any]:
    try:
        return _pilot_mgr(request).flag_duplicate(body.source_record_id, body.reviewer, body.partner_id, body.reason)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/review/request-clarification")
def review_request_clarification(body: PilotReverseRequest, request: Request) -> dict[str, Any]:
    try:
        return _pilot_mgr(request).request_clarification(body.source_record_id, body.reviewer, body.reason)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


# --- 0.4.0 Verified Merchant & Category Learning System ---
class LearnCorrectionRequest(BaseModel):
    source_transaction_id: str
    original_description: str
    confirmed_merchant: str
    confirmed_category: str | None = None
    confirmed_transaction_type: str | None = "expense"
    aliases: list[str] = Field(default_factory=list)
    is_recurring_identity: bool = False
    match_type: str = "normalized_exact"
    matching_conditions: dict[str, Any] = Field(default_factory=dict)
    priority: int = 100
    confirmation_method: str = "human_telegram_confirmation"
    confirmed_by: str = "owner"
    reason: str = "Confirmed human correction"


class RuleUpdateRequest(BaseModel):
    actor: str = "owner"
    reason: str
    confirmed_category: str | None = None
    confirmed_merchant: str | None = None
    confirmed_transaction_type: str | None = None
    priority: int | None = None
    matching_conditions: dict[str, Any] | None = None


class RuleStatusRequest(BaseModel):
    actor: str = "owner"
    reason: str


class RuleRevertRequest(BaseModel):
    target_version: int
    actor: str = "owner"
    reason: str


class RuleConflictResolveRequest(BaseModel):
    winning_rule_id: str
    disable_rule_ids: list[str] = Field(default_factory=list)
    actor: str = "owner"
    reason: str


class AliasAddRequest(BaseModel):
    alias: str
    actor: str = "owner"
    reason: str


class LearningEvalRequest(BaseModel):
    transaction: dict[str, Any]
    record_match: bool = True


class RecurringStatusRequest(BaseModel):
    status: str = Field(..., pattern="^(detected|confirmed|dismissed)$")


@router.post("/learning/learn")
def learning_create_rule(body: LearnCorrectionRequest, request: Request) -> dict[str, Any]:
    try:
        return _learning_engine(request).learn_from_correction(**body.model_dump())
    except LearningError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/learning/rules")
def learning_list_rules(request: Request, merchant: str | None = None, status: str | None = None) -> dict[str, Any]:
    return {"rules": _learning_engine(request).list_rules(merchant=merchant, status=status)}


@router.get("/learning/rules/{rule_id}")
def learning_rule_detail(rule_id: str, request: Request) -> dict[str, Any]:
    try:
        return _learning_engine(request).get_rule_detail(rule_id)
    except LearningError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.put("/learning/rules/{rule_id}")
def learning_update_rule(rule_id: str, body: RuleUpdateRequest, request: Request) -> dict[str, Any]:
    try:
        return _learning_engine(request).update_rule(rule_id, **body.model_dump())
    except LearningError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/learning/rules/{rule_id}/enable")
def learning_enable_rule(rule_id: str, body: RuleStatusRequest, request: Request) -> dict[str, Any]:
    try:
        return _learning_engine(request).set_rule_status(rule_id, "active", body.actor, body.reason)
    except LearningError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/learning/rules/{rule_id}/disable")
def learning_disable_rule(rule_id: str, body: RuleStatusRequest, request: Request) -> dict[str, Any]:
    try:
        return _learning_engine(request).set_rule_status(rule_id, "disabled", body.actor, body.reason)
    except LearningError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/learning/rules/{rule_id}/retire")
def learning_retire_rule(rule_id: str, body: RuleStatusRequest, request: Request) -> dict[str, Any]:
    try:
        return _learning_engine(request).set_rule_status(rule_id, "retired", body.actor, body.reason)
    except LearningError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/learning/rules/{rule_id}/revert")
def learning_revert_rule(rule_id: str, body: RuleRevertRequest, request: Request) -> dict[str, Any]:
    try:
        return _learning_engine(request).revert_rule(rule_id, body.target_version, body.actor, body.reason)
    except LearningError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/learning/rules/resolve-conflict")
def learning_resolve_conflict(body: RuleConflictResolveRequest, request: Request) -> dict[str, Any]:
    try:
        return _learning_engine(request).resolve_conflict(body.winning_rule_id, body.disable_rule_ids, body.actor, body.reason)
    except LearningError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/learning/merchants/{merchant_key}/aliases")
def learning_add_alias(merchant_key: str, body: AliasAddRequest, request: Request) -> dict[str, Any]:
    try:
        return _learning_engine(request).add_verified_alias(merchant_key, body.alias, body.actor, body.reason)
    except LearningError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/learning/merchants")
def learning_list_merchants(request: Request) -> dict[str, Any]:
    return {"merchants": _learning_engine(request).list_merchants()}


@router.post("/learning/evaluate")
def learning_evaluate(body: LearningEvalRequest, request: Request) -> dict[str, Any]:
    return _learning_engine(request).apply_verified_rules(body.transaction, record_match=body.record_match)


@router.get("/learning/audit")
def learning_audit(request: Request, rule_id: str | None = None) -> dict[str, Any]:
    return {"events": _learning_engine(request).get_audit_trail(rule_id=rule_id)}


# --- 0.4.0 Financial Insights & Recurring Payments ---
@router.post("/insights")
def insights_endpoint(body: TxSnapshotRequest, request: Request) -> dict[str, Any]:
    txs = _merge_with_manual(request, body.transactions)
    rec = _recurring_engine(request).get_overview(body.reference_date)
    return compute_financial_insights(txs, rec["active_series"], body.reference_date, _own_aliases(request))


@router.post("/recurring/sync")
def recurring_sync(body: TxSnapshotRequest, request: Request) -> dict[str, Any]:
    txs = _merge_with_manual(request, body.transactions)
    return _recurring_engine(request).sync_from_transactions(txs, body.reference_date, _own_aliases(request))


@router.get("/recurring")
def recurring_overview(request: Request, reference_date: str | None = None) -> dict[str, Any]:
    return _recurring_engine(request).get_overview(reference_date)


@router.post("/recurring/{series_id}/status")
def recurring_set_status(series_id: str, body: RecurringStatusRequest, request: Request) -> dict[str, Any]:
    try:
        return _recurring_engine(request).set_status(series_id, body.status)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


# --- 0.5.0 Proactive Notifications & Financial Assistant Q&A ---
class NotificationAckRequest(BaseModel):
    delivered: bool
    error_message: str | None = None


class NotificationEnqueueRequest(BaseModel):
    dedup_key: str
    notif_type: str
    title: str
    body_html: str
    severity: str = "info"
    financial_impact_eur: float = 0.0
    force_immediate: bool = False


class AssistantQueryRequest(BaseModel):
    question: str
    transactions: list[dict[str, Any]] = Field(default_factory=list, max_length=5000)
    reference_date: str | None = None


@router.post("/notifications/due")
def notifications_due(body: TxSnapshotRequest, request: Request) -> dict[str, Any]:
    txs = _merge_with_manual(request, body.transactions)
    budgets = _budgets_for_snapshot(request, body)
    rec_eng = _recurring_engine(request)
    rec_eng.sync_from_transactions(txs, body.reference_date, _own_aliases(request))
    le_cnt = len(_learning_engine(request).list_rules(status="active"))
    return _notif_hub(request).build_and_queue_due_digests(
        txs,
        budgets,
        own_aliases=_own_aliases(request),
        recurring_engine=rec_eng,
        learning_count=le_cnt,
        bank_session_store=_bank_session_store(request),
    )


@router.post("/notifications/{notif_id}/ack")
def notifications_ack(notif_id: int, body: NotificationAckRequest, request: Request) -> dict[str, Any]:
    try:
        return _notif_hub(request).ack_delivery(notif_id, body.delivered, body.error_message)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/notifications/enqueue")
def notifications_enqueue(body: NotificationEnqueueRequest, request: Request) -> dict[str, Any]:
    return _notif_hub(request).enqueue(**body.model_dump())


@router.get("/notifications/history")
def notifications_history(request: Request, limit: int = 50) -> dict[str, Any]:
    return {"notifications": _notif_hub(request).get_history(limit=limit)}


@router.post("/assistant/query")
def assistant_query(body: AssistantQueryRequest, request: Request) -> dict[str, Any]:
    txs = _merge_with_manual(request, body.transactions)
    budgets = _budget_store(request).get_all()
    rec_ov = _recurring_engine(request).get_overview(body.reference_date)
    return answer_financial_question(body.question, txs, budgets, rec_ov, body.reference_date, _own_aliases(request))


# --- 0.5.2 Enable Banking Session & Consent Management ---
class BankAuthStateRequest(BaseModel):
    state: str
    aspsp_name: str
    aspsp_country: str = "DE"
    valid_until_requested: str = ""


class BankSessionSaveRequest(BaseModel):
    session_id: str
    aspsp_name: str
    aspsp_country: str = "DE"
    accounts: list[dict[str, Any]]
    valid_until: str
    provider: str = "enable_banking"
    state: str | None = None


class BankSyncRecordRequest(BaseModel):
    status: str = "ok"
    synced_count: int = 0
    error_message: str | None = None
    synced_at: str | None = None


@router.post("/bank/auth-state")
def bank_record_auth_state(body: BankAuthStateRequest, request: Request) -> dict[str, Any]:
    return _bank_session_store(request).record_auth_state(**body.model_dump())


@router.post("/bank/sessions")
def bank_save_session(body: BankSessionSaveRequest, request: Request) -> dict[str, Any]:
    try:
        sess = _bank_session_store(request).save_session(**body.model_dump())
        return {"saved": True, "session": sess}
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@router.get("/bank/sessions/active")
def bank_get_active_session(request: Request, provider: str = "enable_banking") -> dict[str, Any]:
    return _bank_session_store(request).get_active_session(provider=provider)


@router.post("/bank/sessions/{session_id}/sync")
def bank_record_sync(session_id: str, body: BankSyncRecordRequest, request: Request) -> dict[str, Any]:
    try:
        sess = _bank_session_store(request).record_sync(session_id, **body.model_dump())
        return {"updated": True, "session": sess}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
