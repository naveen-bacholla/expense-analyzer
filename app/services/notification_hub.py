"""Phase 0.5.0 — Intelligent Notification Hub & Persistent Proactive Delivery State.

Handles:
- Scheduled daily summary at 20:00 Europe/Berlin (DST-safe via ZoneInfo('Europe/Berlin'))
- Scheduled weekly summary on Sunday at 19:00 Europe/Berlin
- Unified prioritization: immediate alerts vs digest vs suppressed_duplicate
- Persistent delivery state, bounded exponential-backoff retries (max 4), dead-letter handling
- Deduplication keys preventing spam or duplicate sends across restarts/retries
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.services.expense_app import DEFAULT_STATE_DB, _fmt_eur, build_report
from app.services.insights_engine import compute_financial_insights
from app.services.recurring_engine import RecurringEngine

BERLIN_TZ = ZoneInfo("Europe/Berlin")
MAX_DELIVERY_ATTEMPTS = 4
BASE_RETRY_SECONDS = 300  # 5m, 10m, 20m capped at 1h


class NotificationHub:
    def __init__(self, db_path: Path = DEFAULT_STATE_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS notifications (
                    notif_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedup_key TEXT UNIQUE NOT NULL,
                    notif_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    delivery_tier TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body_html TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 4,
                    next_retry_at TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    delivered_at TEXT,
                    updated_at TEXT NOT NULL
                );
                """
            )

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path))
        c.row_factory = sqlite3.Row
        return c

    def enqueue(
        self,
        dedup_key: str,
        notif_type: str,
        title: str,
        body_html: str,
        severity: str = "info",
        financial_impact_eur: float = 0.0,
        force_immediate: bool = False,
    ) -> dict[str, Any]:
        """Prioritize and enqueue a notification safely with dedup_key protection."""
        sev = severity.lower()
        if force_immediate or sev in {"critical", "error"} or (sev == "warning" and financial_impact_eur >= 100.0):
            tier = "immediate"
        else:
            tier = "digest"
        now_utc = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            existing = c.execute("SELECT * FROM notifications WHERE dedup_key=?", (dedup_key,)).fetchone()
            if existing:
                return {"deduplicated": True, "notification": dict(existing)}
            cur = c.execute(
                """
                INSERT INTO notifications (
                    dedup_key, notif_type, severity, delivery_tier, title, body_html,
                    status, attempts, max_attempts, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,'queued',0,?,?,?)
                """,
                (dedup_key, notif_type, sev, tier, title, body_html, MAX_DELIVERY_ATTEMPTS, now_utc, now_utc),
            )
            return {"deduplicated": False, "notification": dict(c.execute("SELECT * FROM notifications WHERE notif_id=?", (cur.lastrowid,)).fetchone())}

    def build_and_queue_due_digests(
        self,
        txs: list[dict[str, Any]],
        budgets: dict[str, Any],
        now_utc: dt.datetime | None = None,
        own_aliases: list[str] | None = None,
        recurring_engine: RecurringEngine | None = None,
        learning_count: int = 0,
        bank_session_store: Any | None = None,
    ) -> dict[str, Any]:
        """Check Europe/Berlin schedule windows and queue daily (20:00) / weekly (Sun 19:00) digests."""
        ref_utc = now_utc or dt.datetime.now(dt.timezone.utc)
        local = ref_utc.astimezone(BERLIN_TZ)
        day_key = local.date().isoformat()
        iso = local.isocalendar()
        week_key = f"{iso.year}-W{iso.week:02d}"

        queued: list[str] = []
        rec_ov = recurring_engine.get_overview(day_key) if recurring_engine else {"active_series": [], "upcoming_7d": [], "price_alerts": []}
        ins = compute_financial_insights(txs, rec_ov["active_series"], day_key, own_aliases)

        # Daily digest window: 20:00–20:59 Europe/Berlin (once per local day!)
        if local.hour == 20:
            drep = build_report("daily", txs, budgets, day_key, own_aliases)
            rev = build_report("review_summary", txs, budgets, day_key, own_aliases)
            up_line = (
                f"🔁 Upcoming bills (7d): <b>{len(rec_ov['upcoming_7d'])}</b>"
                + ("" if not rec_ov["upcoming_7d"] else " — " + ", ".join(f"{u['merchant_name']} ({_fmt_eur(u['last_amount_eur'])})" for u in rec_ov["upcoming_7d"][:3]))
            )
            auto_lines = []
            for t in txs:
                if str(t.get("review_status") or "") != "auto_categorized":
                    continue
                if str(t.get("flow_type") or "") not in ("expense", "refund"):
                    continue
                d = str(t.get("transaction_date") or t.get("effective_date") or t.get("booking_date") or "")[:10]
                if d != day_key:
                    continue
                store = str(t.get("extracted_merchant") or t.get("counterparty_name") or "Unknown").strip() or "Unknown"
                store = store.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")[:32]
                raw_amt = t.get("amount_base") if t.get("amount_base") is not None else t.get("amount")
                amt = abs(float(raw_amt or 0))
                cat = str(t.get("final_category") or "Uncategorized").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                auto_lines.append(f"• {store} · {_fmt_eur(amt)} · {cat}")
            if auto_lines:
                shown = auto_lines[:25]
                extra = len(auto_lines) - len(shown)
                auto_block = "<b>✅ Auto-categorized today</b>\n" + "\n".join(shown) + (f"\n… and {extra} more" if extra else "")
            else:
                auto_block = "<b>✅ Auto-categorized today</b>\nNone"

            body = "\n\n".join([
                f"<b>🌅 Daily Expense Summary — {day_key}</b>",
                drep["text_html"],
                auto_block,
                up_line,
                f"🔍 Pending review: <b>{rev['pending']}</b> | Verified learned rules: <b>{learning_count}</b>",
            ])
            r = self.enqueue(f"daily:{day_key}", "daily_digest", f"Daily Digest {day_key}", body, severity="info", force_immediate=True)
            if not r["deduplicated"]:
                queued.append(f"daily:{day_key}")

        # Weekly digest window: Sunday (weekday == 6) 19:00–19:59 Europe/Berlin (once per ISO week!)
        if local.weekday() == 6 and local.hour == 19:
            wrep = build_report("weekly", txs, budgets, day_key, own_aliases)
            rev = build_report("review_summary", txs, budgets, day_key, own_aliases)
            body = "\n\n".join([
                f"<b>📅 Weekly Expense Recap — {week_key} (Mon–Sun)</b>",
                wrep["text_html"],
                ins["text_html"],
                rec_ov.get("text_html", ""),
                f"🔍 Pending review: <b>{rev['pending']}</b> | Verified learned rules: <b>{learning_count}</b>",
            ])
            r = self.enqueue(f"weekly:{week_key}", "weekly_digest", f"Weekly Digest {week_key}", body, severity="info", force_immediate=True)
            if not r["deduplicated"]:
                queued.append(f"weekly:{week_key}")

        # Immediate alert: recurring price change >=10% and >=€2.
        # Dedup per series and the specific baseline->last amount event, not per ISO week,
        # so the same unchanged price change is not re-sent when the week rolls over.
        for pa in rec_ov.get("price_alerts", []):
            key = (
                f"price_change:{pa['series_id']}:"
                f"{float(pa['baseline_amount_eur']):.2f}:"
                f"{float(pa['last_amount_eur']):.2f}"
            )
            body = (
                f"<b>⚠️ Recurring Payment Changed</b>\n"
                f"{pa['merchant_name']}: {_fmt_eur(pa['baseline_amount_eur'])} → <b>{_fmt_eur(pa['last_amount_eur'])}</b> ({pa['price_change_pct']:+.1f}%)"
            )
            r = self.enqueue(key, "recurring_price_change", "Recurring Price Change", body, severity="warning", financial_impact_eur=abs(pa["last_amount_eur"] - pa["baseline_amount_eur"]), force_immediate=True)
            if not r["deduplicated"]:
                queued.append(key)

        # Consent expiry reminder (14, 7, 1 day(s) before valid_until, or expired)
        if bank_session_store is not None:
            rem = bank_session_store.get_due_consent_reminder(now_utc=ref_utc)
            if rem is not None:
                days = rem["days_remaining"]
                exp_date = rem["valid_until"][:10]
                aspsp = rem["aspsp_name"]
                if days <= 0:
                    title = "Bank Consent Expired"
                    body = (
                        f"<b>⚠️ {aspsp} Consent Expired</b>\n"
                        f"Access expired on <b>{exp_date}</b>. Automatic bank sync is paused.\n"
                        f"Run <code>/bankconnect</code> to renew access."
                    )
                    sev = "critical"
                else:
                    day_lbl = "day" if days == 1 else "days"
                    title = f"Bank Consent Expiring in {days} {day_lbl}"
                    body = (
                        f"<b>⏳ {aspsp} Consent Expiring Soon</b>\n"
                        f"Your Open Banking access expires in <b>{days} {day_lbl}</b> (on {exp_date}).\n"
                        f"Run <code>/bankconnect</code> to renew without interruption."
                    )
                    sev = "warning"
                r = self.enqueue(rem["dedup_key"], "bank_consent_expiry", title, body, severity=sev, force_immediate=True)
                if not r["deduplicated"]:
                    queued.append(rem["dedup_key"])

        return {"local_time_berlin": local.isoformat(), "newly_queued": queued, "due_now": self.get_due_notifications(ref_utc)}

    def get_due_notifications(self, now_utc: dt.datetime | None = None, limit: int = 10) -> list[dict[str, Any]]:
        now_iso = (now_utc or dt.datetime.now(dt.timezone.utc)).isoformat()
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT * FROM notifications
                WHERE delivery_tier='immediate'
                  AND (status='queued' OR (status='retry_scheduled' AND next_retry_at <= ?))
                ORDER BY notif_id ASC LIMIT ?
                """,
                (now_iso, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def ack_delivery(self, notif_id: int, delivered: bool, error_message: str | None = None, now_utc: dt.datetime | None = None) -> dict[str, Any]:
        now = now_utc or dt.datetime.now(dt.timezone.utc)
        now_iso = now.isoformat()
        with self._conn() as c:
            row = c.execute("SELECT * FROM notifications WHERE notif_id=?", (notif_id,)).fetchone()
            if not row:
                raise ValueError(f"Notification {notif_id} not found")
            if delivered:
                c.execute(
                    "UPDATE notifications SET status='delivered', attempts=attempts+1, delivered_at=?, next_retry_at=NULL, last_error=NULL, updated_at=? WHERE notif_id=?",
                    (now_iso, now_iso, notif_id),
                )
            else:
                att = int(row["attempts"]) + 1
                max_att = int(row["max_attempts"])
                err = (error_message or "Telegram delivery failed")[:300]
                if att >= max_att:
                    c.execute(
                        "UPDATE notifications SET status='failed_dead_letter', attempts=?, next_retry_at=NULL, last_error=?, updated_at=? WHERE notif_id=?",
                        (att, err, now_iso, notif_id),
                    )
                else:
                    delay = min(3600, BASE_RETRY_SECONDS * (2 ** (att - 1)))
                    nxt = (now + dt.timedelta(seconds=delay)).isoformat()
                    c.execute(
                        "UPDATE notifications SET status='retry_scheduled', attempts=?, next_retry_at=?, last_error=?, updated_at=? WHERE notif_id=?",
                        (att, nxt, err, now_iso, notif_id),
                    )
            return dict(c.execute("SELECT * FROM notifications WHERE notif_id=?", (notif_id,)).fetchone())

    def get_history(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM notifications ORDER BY notif_id DESC LIMIT ?", (limit,)).fetchall()]
