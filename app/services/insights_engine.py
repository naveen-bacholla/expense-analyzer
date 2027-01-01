"""Phase 0.4.0 — Deterministic Financial Insights Engine (zero external AI, privacy-safe).

Computes explainable spending intelligence strictly from deduplicated active transactions:
- Month-over-month spend trend and top growing/shrinking categories
- Unusual/anomalous expense detection (>=2x merchant median and >=€15 above typical, or >=€200)
- Top category & merchant concentration
- Savings / cashflow rate
- Recurring burn rate (monthly equivalent)
"""
from __future__ import annotations

import datetime as dt
import statistics
from collections import defaultdict
from typing import Any

from app.services.expense_app import (
    _amount_of,
    _canonical_cat_of,
    _dedupe_txs,
    _fmt_eur,
    _is_counted_expense,
    _is_income,
    _mask_display,
    _now_berlin,
    _tx_date,
)


def _prev_month(month_key: str) -> str:
    y, m = map(int, month_key.split("-"))
    if m == 1:
        return f"{y - 1}-12"
    return f"{y}-{m - 1:02d}"


def compute_financial_insights(
    txs: list[dict[str, Any]],
    recurring_items: list[dict[str, Any]] | None = None,
    ref_date_iso: str | None = None,
    own_aliases: list[str] | None = None,
) -> dict[str, Any]:
    now_d = dt.date.fromisoformat(ref_date_iso[:10]) if ref_date_iso else _now_berlin().date()
    cur_m = now_d.isoformat()[:7]
    prev_m = _prev_month(cur_m)

    deduped, dup_skipped = _dedupe_txs(txs)
    cur_exp: list[dict[str, Any]] = []
    prev_exp: list[dict[str, Any]] = []
    cur_inc = 0.0
    by_merch_history: dict[str, list[float]] = defaultdict(list)

    for tx in deduped:
        d = _tx_date(tx)
        if not d:
            continue
        amt = _amount_of(tx)
        if _is_income(tx) and d[:7] == cur_m:
            cur_inc += amt
        if _is_counted_expense(tx):
            m = _mask_display(tx.get("extracted_merchant") or tx.get("merchant_display_name") or tx.get("counterparty_name"), own_aliases)
            by_merch_history[m].append(amt)
            if d[:7] == cur_m:
                cur_exp.append(tx)
            elif d[:7] == prev_m:
                prev_exp.append(tx)

    cur_sum = sum(_amount_of(t) for t in cur_exp)
    prev_sum = sum(_amount_of(t) for t in prev_exp)
    delta_eur = cur_sum - prev_sum
    delta_pct = round((delta_eur / prev_sum) * 100.0, 1) if prev_sum > 0 else None

    cur_by_cat: dict[str, float] = defaultdict(float)
    prev_by_cat: dict[str, float] = defaultdict(float)
    cur_by_merch: dict[str, float] = defaultdict(float)
    for t in cur_exp:
        amt = _amount_of(t)
        cur_by_cat[_canonical_cat_of(t)] += amt
        cur_by_merch[_mask_display(t.get("extracted_merchant") or t.get("merchant_display_name") or t.get("counterparty_name"), own_aliases)] += amt
    for t in prev_exp:
        prev_by_cat[_canonical_cat_of(t)] += _amount_of(t)

    cat_deltas = []
    for cat in sorted(set(cur_by_cat) | set(prev_by_cat)):
        cv, pv = cur_by_cat.get(cat, 0.0), prev_by_cat.get(cat, 0.0)
        cat_deltas.append({"category": cat, "current_eur": round(cv, 2), "previous_eur": round(pv, 2), "delta_eur": round(cv - pv, 2)})
    cat_deltas.sort(key=lambda x: -abs(x["delta_eur"]))

    # Anomaly detection (conservative deterministic rules)
    anomalies = []
    for t in cur_exp:
        amt = _amount_of(t)
        m = _mask_display(t.get("extracted_merchant") or t.get("merchant_display_name") or t.get("counterparty_name"), own_aliases)
        hist = by_merch_history.get(m, [])
        if amt >= 200.0:
            anomalies.append({"id": t.get("id"), "merchant": m, "amount_eur": round(amt, 2), "date": _tx_date(t), "reason": "high_value_expense"})
        elif len(hist) >= 3:
            med = statistics.median(hist)
            if amt >= med * 2.0 and (amt - med) >= 15.0:
                anomalies.append({"id": t.get("id"), "merchant": m, "amount_eur": round(amt, 2), "median_eur": round(med, 2), "date": _tx_date(t), "reason": "unusual_spike_vs_merchant_median"})

    # Recurring monthly burn rate
    rec_items = recurring_items or []
    rec_monthly = 0.0
    for r in rec_items:
        amt = float(r.get("avg_amount_eur") or 0.0)
        cad = r.get("cadence")
        if cad == "weekly":
            rec_monthly += amt * (52.0 / 12.0)
        elif cad == "biweekly":
            rec_monthly += amt * (26.0 / 12.0)
        elif cad == "quarterly":
            rec_monthly += amt / 3.0
        else:
            rec_monthly += amt

    savings_rate = round(((cur_inc - cur_sum) / cur_inc) * 100.0, 1) if cur_inc > 0 else None
    top_cats = [{"category": c, "amount_eur": round(v, 2), "share_pct": round(v / cur_sum * 100.0, 1) if cur_sum else 0.0} for c, v in sorted(cur_by_cat.items(), key=lambda x: -x[1])[:5]]
    top_merch = [{"merchant": m, "amount_eur": round(v, 2)} for m, v in sorted(cur_by_merch.items(), key=lambda x: -x[1])[:5]]

    lines = [
        f"<b>💡 Financial Insights ({cur_m})</b>",
        f"• Spend: <b>{_fmt_eur(cur_sum)}</b> (prev {prev_m}: {_fmt_eur(prev_sum)}" + (f", {delta_pct:+.1f}%)" if delta_pct is not None else ")"),
    ]
    if savings_rate is not None:
        lines.append(f"• Savings rate: <b>{savings_rate:.1f}%</b> (Income: {_fmt_eur(cur_inc)})")
    if rec_monthly > 0:
        lines.append(f"• Recurring burn rate: <b>{_fmt_eur(rec_monthly)}/mo</b> ({len(rec_items)} series)")
    if top_cats:
        lines.append("• Top drivers: " + ", ".join(f"{x['category']} ({x['share_pct']:.0f}%)" for x in top_cats[:3]))
    if anomalies:
        lines.append(f"• Anomalies flagged: <b>{len(anomalies)}</b>")
        for a in anomalies[:3]:
            lines.append(f"  ⚠️ {a['merchant']}: {_fmt_eur(a['amount_eur'])} ({a['date']}, {a['reason']})")
    else:
        lines.append("• Anomalies flagged: <b>0</b>")

    return {
        "month_key": cur_m,
        "previous_month_key": prev_m,
        "current_spend_eur": round(cur_sum, 2),
        "previous_spend_eur": round(prev_sum, 2),
        "spend_delta_eur": round(delta_eur, 2),
        "spend_delta_pct": delta_pct,
        "current_income_eur": round(cur_inc, 2),
        "savings_rate_pct": savings_rate,
        "recurring_monthly_burn_eur": round(rec_monthly, 2),
        "top_categories": top_cats,
        "top_merchants": top_merch,
        "category_deltas": cat_deltas[:8],
        "anomalies": anomalies,
        "duplicates_excluded": dup_skipped,
        "text_html": "\n".join(lines),
    }
