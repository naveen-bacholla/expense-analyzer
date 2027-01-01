"""Phase 0.5.0 — Actionable Financial Assistant Q&A Engine.

Reuses BudgetStore, RecurringEngine, InsightsEngine, and build_report (zero duplicated math).
Clearly distinguishes predicted recurring payments from actual recorded transactions.
"""
from __future__ import annotations

import calendar
import datetime as dt
from typing import Any

from app.services.expense_app import _fmt_eur, _mask_display, _now_berlin, build_report, compute_budget_report
from app.services.insights_engine import compute_financial_insights
from app.services.food_budget import is_food_category


def answer_financial_question(
    question: str,
    txs: list[dict[str, Any]],
    budgets: dict[str, Any],
    recurring_overview: dict[str, Any],
    ref_date_iso: str | None = None,
    own_aliases: list[str] | None = None,
) -> dict[str, Any]:
    q = (question or "").strip().lower()
    now_d = dt.date.fromisoformat(ref_date_iso[:10]) if ref_date_iso else _now_berlin().date()
    day_iso = now_d.isoformat()

    if any(k in q for k in ("today", "heute")):
        rep = build_report("daily", txs, budgets, day_iso, own_aliases)
        return {"intent": "spend_today", "reply_html": rep["text_html"], "data": rep}

    if any(k in q for k in ("remain", "left", "budget", "exceed", "forecast", "projek")):
        brep = compute_budget_report(txs, budgets, day_iso)
        w, m = brep["weekly"], brep["monthly"]
        days_in_month = calendar.monthrange(now_d.year, now_d.month)[1]
        elapsed = max(1, now_d.day)
        linear_proj = (m["spent_eur"] / elapsed) * days_in_month
        # Add PREDICTED upcoming recurring bills falling later this month (distinct from actual!)
        month_end = dt.date(now_d.year, now_d.month, days_in_month)
        pred_bills = [
            u for u in recurring_overview.get("active_series", [])
            if is_food_category(u.get("category"))
            and now_d.isoformat() < u.get("next_expected_date", "") <= month_end.isoformat()
        ]
        pred_sum = sum(float(u.get("last_amount_eur") or 0.0) for u in pred_bills)
        projected_total = m["spent_eur"] + pred_sum
        likely_exceed = projected_total > m["limit_eur"] or linear_proj > m["limit_eur"]
        lines = [
            "<b>🎯 Food Budget Status &amp; Forecast</b>",
            f"• Weekly remaining ({brep['iso_week']}): <b>{_fmt_eur(w['remaining_eur'])}</b> ({_fmt_eur(w['spent_eur'])} / {_fmt_eur(w['limit_eur'])}, {w['utilization_pct']}%)",
            f"• Monthly remaining ({brep['month_key']}): <b>{_fmt_eur(m['remaining_eur'])}</b> ({_fmt_eur(m['spent_eur'])} / {_fmt_eur(m['limit_eur'])}, {m['utilization_pct']}%)",
            f"• <i>PREDICTED</i> upcoming food expenses this month: <b>{_fmt_eur(pred_sum)}</b> ({len(pred_bills)} bill(s))",
            f"• Actual + predicted total: <b>{_fmt_eur(projected_total)}</b> (linear run-rate: {_fmt_eur(linear_proj)})",
            f"• Likely to exceed monthly budget? <b>{'YES ⚠️' if likely_exceed else 'No ✅'}</b>",
        ]
        return {
            "intent": "budget_and_forecast",
            "likely_exceed": likely_exceed,
            "predicted_upcoming_eur": round(pred_sum, 2),
            "projected_month_total_eur": round(projected_total, 2),
            "reply_html": "\n".join(lines),
        }

    if any(k in q for k in ("week", "woche")):
        rep = build_report("weekly", txs, budgets, day_iso, own_aliases)
        return {"intent": "spend_week", "reply_html": rep["text_html"], "data": rep}

    if any(k in q for k in ("next", "expected", "upcoming", "due", "bill")):
        up = recurring_overview.get("upcoming_7d", [])
        lines = ["<b>🔁 Next Expected Payments (PREDICTED — not actual tx)</b>"]
        if not up:
            lines.append("No recurring payments predicted in the next 7 days.")
        for u in up[:8]:
            lines.append(f"• {u['merchant_name']}: <b>{_fmt_eur(u['last_amount_eur'])}</b> — est. {u['next_expected_date']} (in {u['days_until_due']}d)")
        return {"intent": "next_expected_payments", "upcoming": up, "reply_html": "\n".join(lines)}

    if any(k in q for k in ("chang", "price", "increase", "spike")):
        pa = recurring_overview.get("price_alerts", [])
        lines = ["<b>⚠️ Recurring Payment Changes</b>"]
        if not pa:
            lines.append("No recurring payment price changes detected.")
        for p in pa[:8]:
            lines.append(f"• {p['merchant_name']}: {_fmt_eur(p['baseline_amount_eur'])} → <b>{_fmt_eur(p['last_amount_eur'])}</b> ({p['price_change_pct']:+.1f}%)")
        return {"intent": "recurring_changed", "price_alerts": pa, "reply_html": "\n".join(lines)}

    if any(k in q for k in ("attention", "review", "pending")):
        pend = [t for t in txs if t.get("review_status") == "pending_clarification" or t.get("final_category") == "Uncategorized"]
        pend.sort(key=lambda t: -abs(float(t.get("amount") or 0.0)))
        lines = [f"<b>🔍 Transactions Needing Attention ({len(pend)})</b>"]
        for t in pend[:6]:
            lines.append(f"• <b>#{t.get('id')}</b> | {_fmt_eur(float(t.get('amount') or 0.0))} | {_mask_display(t.get('extracted_merchant') or t.get('counterparty_name'), own_aliases)}")
        return {"intent": "needs_attention", "pending_count": len(pend), "reply_html": "\n".join(lines)}

    if any(k in q for k in ("unknown", "unrecognized", "merchant")):
        unk = sorted({
            _mask_display(t.get("extracted_merchant") or t.get("counterparty_name"), own_aliases)
            for t in txs
            if (t.get("final_category") == "Uncategorized" or t.get("review_status") == "pending_clarification")
            and (t.get("extracted_merchant") or t.get("counterparty_name"))
        })
        lines = [f"<b>❓ Unknown / Unverified Merchants ({len(unk)})</b>"]
        for m in unk[:12]:
            lines.append(f"• {m}")
        return {"intent": "unknown_merchants", "merchants": unk, "reply_html": "\n".join(lines)}

    if any(k in q for k in ("categor", "most", "top", "consuming")):
        ins = compute_financial_insights(txs, recurring_overview.get("active_series", []), day_iso, own_aliases)
        tc = ins["top_categories"]
        lines = [f"<b>📊 Top Spending Categories ({ins['month_key']})</b>"]
        if not tc:
            lines.append("No confirmed expenses this month yet.")
        for x in tc[:6]:
            lines.append(f"• {x['category']}: <b>{_fmt_eur(x['amount_eur'])}</b> ({x['share_pct']:.1f}%)")
        return {"intent": "top_categories", "top_categories": tc, "reply_html": "\n".join(lines)}

    # Default overview
    ins = compute_financial_insights(txs, recurring_overview.get("active_series", []), day_iso, own_aliases)
    return {"intent": "overview", "reply_html": ins["text_html"], "data": ins}
