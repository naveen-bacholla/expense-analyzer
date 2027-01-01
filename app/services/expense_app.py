"""Unified Expense Manager application service (budgets, reports, recurring, manual, Telegram UX).

Strictly advisory & read-only regarding production n8n Data Tables:
- Budget configs persist in isolated app_state/expense_app.sqlite.
- Reports exclude duplicate candidates, own-account transfers, refunds, and income from expenses.
- Uses Europe/Berlin wall-clock timezone and Monday–Sunday ISO weeks.
- Formats amounts cleanly in EUR with ASCII/Unicode bar charts and privacy masking.
"""
from __future__ import annotations
from app.services.food_budget import DEFAULT_WEEKLY_BUDGET, DEFAULT_MONTHLY_BUDGET, is_food_budget_tx, is_food_category, food_budget_amount

import datetime as dt
import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.policies.safety import mask_own_account_aliases, mask_sensitive_text
from app.policies.taxonomy import APPROVED_CATEGORY_SET, APPROVED_EXPENSE_CATEGORIES

BERLIN_TZ = ZoneInfo("Europe/Berlin")
DEFAULT_STATE_DB = Path("/app/app_state/expense_app.sqlite")

CATEGORY_ALIASES: dict[str, str] = {
    "food": "Groceries", "supermarket": "Groceries", "grocery": "Groceries", "groceries": "Groceries",
    "dining": "Dining & Coffee", "restaurant": "Dining & Coffee", "lunch": "Dining & Coffee",
    "dinner": "Dining & Coffee", "coffee": "Dining & Coffee", "cafe": "Dining & Coffee",
    "kebab": "Dining & Coffee", "doner": "Dining & Coffee", "döner": "Dining & Coffee",
    "bus": "Transport", "train": "Transport", "taxi": "Transport", "uber": "Transport",
    "scooter": "Transport", "voi": "Transport", "fuel": "Transport", "transport": "Transport",
    "rent": "Rent & Housing", "housing": "Rent & Housing",
    "internet": "Utilities", "mobile": "Utilities", "telecom": "Utilities",
    "phone": "Utilities", "electricity": "Utilities", "utilities": "Utilities", "water": "Utilities",
    "sub": "Subscriptions", "subscription": "Subscriptions", "subscriptions": "Subscriptions",
    "gym": "Health", "fitness": "Health", "pharmacy": "Health", "doctor": "Health", "health": "Health",
    "shop": "Shopping", "shopping": "Shopping", "clothes": "Shopping",
    "movie": "Entertainment", "cinema": "Entertainment", "entertainment": "Entertainment",
    "course": "Education", "book": "Education", "books": "Education", "education": "Education",
    "hotel": "Travel", "flight": "Travel", "hostel": "Travel", "travel": "Travel",
    "haircut": "Personal Care", "barber": "Personal Care", "drogerie": "Personal Care",
    "gift": "Gifts", "gifts": "Gifts", "tax": "Fees & Taxes", "fee": "Fees & Taxes", "fees": "Fees & Taxes",
    "other": "Other",
}

TELEGRAM_MENU_BUTTONS: list[list[str]] = [
    ["📊 Dashboard", "🔍 Review Transactions"],
    ["➕ Add Expense", "💰 Add Income"],
    ["🎯 Budgets", "📈 Reports"],
    ["⚙️ Settings", "❓ Help"],
]


def _fmt_eur(val: float | None) -> str:
    if val is None:
        return "€0.00"
    return f"€{val:,.2f}".replace(",", " ")


def _bar(pct: float, width: int = 10) -> str:
    clamped = max(0.0, min(1.0, pct / 100.0))
    filled = int(round(clamped * width))
    return "█" * filled + "░" * (width - filled)


def _now_berlin() -> dt.datetime:
    return dt.datetime.now(BERLIN_TZ)


def _iso_week_monday(date_str: str) -> str:
    d = dt.date.fromisoformat(date_str[:10])
    iso = d.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _tx_date(tx: dict[str, Any]) -> str:
    for k in ("transaction_date", "effective_date", "booking_date", "value_date"):
        v = tx.get(k)
        if v and len(str(v)) >= 10:
            return str(v)[:10]
    return ""


def _resolve_category_alias(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip()
    for c in APPROVED_EXPENSE_CATEGORIES:
        if c.lower() == s.lower():
            return c
    low = s.lower()
    if low in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[low]
    # Legacy label proposals
    legacy = {"fitness": "Health", "dining": "Dining & Coffee", "internet / utilities": "Utilities", "mobile / telecom": "Utilities"}
    return legacy.get(low)


def _dedupe_txs(txs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Deduplicate by source_record_id and tx_fingerprint, preserving first confirmed/earliest."""
    seen_srid: set[str] = set()
    seen_fp: set[str] = set()
    out: list[dict[str, Any]] = []
    skipped = 0
    for tx in txs:
        srid = str(tx.get("source_record_id") or "")
        fp = str(tx.get("tx_fingerprint") or "")
        if (srid and srid in seen_srid) or (fp and fp in seen_fp):
            skipped += 1
            continue
        if tx.get("duplicate_status") in {"exact_duplicate", "probable_duplicate", "possible_cross_source_duplicate"}:
            # Do not double-count cross-source duplicate candidates in budget totals
            skipped += 1
            continue
        if srid:
            seen_srid.add(srid)
        if fp:
            seen_fp.add(fp)
        out.append(tx)
    return out, skipped


def _mask_display(val: str | None, own_aliases: list[str] | None = None) -> str:
    if not val:
        return "N/A"
    s = mask_sensitive_text(str(val)) or ""
    if own_aliases:
        s = mask_own_account_aliases(s, own_aliases) or ""
    return s.strip() or "N/A"


class BudgetStore:
    """Isolated SQLite budget store (weekly, monthly, and category budgets)."""

    def __init__(self, db_path: Path = DEFAULT_STATE_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS budgets (
                    scope_key TEXT PRIMARY KEY,
                    limit_eur REAL NOT NULL,
                    warn_pct REAL NOT NULL DEFAULT 80.0,
                    critical_pct REAL NOT NULL DEFAULT 100.0,
                    updated_at TEXT NOT NULL
                );
                """
            )
            now = dt.datetime.now(dt.timezone.utc).isoformat()
            c.execute("INSERT OR IGNORE INTO budgets VALUES ('weekly', 30.0, 80.0, 100.0, ?)", (now,))
            c.execute("INSERT OR IGNORE INTO budgets VALUES ('monthly', 130.0, 80.0, 100.0, ?)", (now,))

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path))
        c.row_factory = sqlite3.Row
        return c

    def get_all(self) -> dict[str, Any]:
        with self._conn() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM budgets ORDER BY scope_key").fetchall()]
        weekly = next((r for r in rows if r["scope_key"] == "weekly"), {"limit_eur": 30.0, "warn_pct": 80.0, "critical_pct": 100.0})
        monthly = next((r for r in rows if r["scope_key"] == "monthly"), {"limit_eur": 130.0, "warn_pct": 80.0, "critical_pct": 100.0})
        categories: dict[str, Any] = {}
        return {"currency": "EUR", "timezone": "Europe/Berlin", "week_start": "monday", "weekly": weekly, "monthly": monthly, "categories": categories}

    def set_budget(self, scope: str, limit_eur: float, warn_pct: float = 80.0, critical_pct: float = 100.0, category: str | None = None) -> dict[str, Any]:
        if limit_eur < 0 or limit_eur > 100000:
            raise ValueError("limit_eur must be between 0 and 100000")
        if not (1 <= warn_pct <= critical_pct <= 200):
            raise ValueError("Thresholds must satisfy 1 <= warn_pct <= critical_pct <= 200")
        if scope == "weekly":
            key = "weekly"
        elif scope == "monthly":
            key = "monthly"
        elif scope == "category":
            raise ValueError("Separate category budgets are disabled; weekly and monthly budgets cover groceries and eating out.")
        else:
            raise ValueError("scope must be 'weekly', 'monthly', or 'category'")
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO budgets (scope_key, limit_eur, warn_pct, critical_pct, updated_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    limit_eur=excluded.limit_eur, warn_pct=excluded.warn_pct,
                    critical_pct=excluded.critical_pct, updated_at=excluded.updated_at
                """,
                (key, round(float(limit_eur), 2), float(warn_pct), float(critical_pct), now),
            )
        return self.get_all()


def _budget_status(spent: float, limit_eur: float, warn_pct: float, critical_pct: float) -> dict[str, Any]:
    pct = (spent / limit_eur * 100.0) if limit_eur > 0 else (100.0 if spent > 0 else 0.0)
    level = "critical" if pct >= critical_pct else ("warning" if pct >= warn_pct else "ok")
    return {
        "spent_eur": round(spent, 2),
        "limit_eur": round(limit_eur, 2),
        "remaining_eur": round(limit_eur - spent, 2),
        "utilization_pct": round(pct, 1),
        "status": level,
        "bar": _bar(pct),
    }


def spending_bucket(tx: dict[str, Any]) -> str:
    """everyday, rent, family, saved, lent, unidentified, own_transfer."""
    cat = str(tx.get("final_category") or "").strip()
    merchant = str(tx.get("extracted_merchant") or tx.get("counterparty_name") or "").strip()
    source = str(tx.get("source_channel") or "").strip()
    desc = str(tx.get("description") or "")
    if source == "gmail" and not merchant and "db infoservices" in desc.lower():
        return "unidentified"
    if cat == "Rent & Housing":
        return "rent"
    if cat == "Family support":
        return "family"
    if cat == "Saved / invested":
        return "saved"
    if cat == "Lent / personal transfer":
        return "lent"
    ft = str(tx.get("flow_type") or "").lower()
    if ft == "own_transfer" or tx.get("is_own_transfer") in (True, 1, "1"):
        return "own_transfer"
    return "everyday"


def _is_counted_expense(tx: dict[str, Any]) -> bool:
    if spending_bucket(tx) != "everyday":
        return False
    ft = str(tx.get("flow_type") or tx.get("engine_transaction_type") or "").lower()
    if ft in {"income", "refund", "reversal", "own_transfer", "third_party_transfer", "cash_withdrawal"}:
        return False
    if ft in {"expense", "bank_fee"}:
        return True
    return str(tx.get("payment_direction") or "").lower() == "debit" and str(tx.get("review_status") or "") in {"auto_categorized", "user_confirmed"}


def _is_income(tx: dict[str, Any]) -> bool:
    ft = str(tx.get("flow_type") or tx.get("engine_transaction_type") or "").lower()
    return ft == "income"


def _is_refund(tx: dict[str, Any]) -> bool:
    ft = str(tx.get("flow_type") or tx.get("engine_transaction_type") or "").lower()
    return ft in {"refund", "reversal"}


def _amount_of(tx: dict[str, Any]) -> float:
    return abs(float(tx.get("amount_base") if tx.get("amount_base") is not None else tx.get("amount") or 0.0))


def _canonical_cat_of(tx: dict[str, Any]) -> str:
    raw = tx.get("final_category") or tx.get("proposed_category") or tx.get("suggested_category") or "Uncategorized"
    return _resolve_category_alias(raw) or str(raw)


def compute_budget_report(txs: list[dict[str, Any]], budgets: dict[str, Any], ref_date_iso: str | None = None) -> dict[str, Any]:
    now_d = dt.date.fromisoformat(ref_date_iso[:10]) if ref_date_iso else _now_berlin().date()
    cur_week = _iso_week_monday(now_d.isoformat())
    cur_month = now_d.isoformat()[:7]

    deduped, dup_skipped = _dedupe_txs(txs)
    week_exp = 0.0
    month_exp = 0.0
    week_refunds = 0.0
    month_refunds = 0.0
    month_by_cat: dict[str, float] = defaultdict(float)

    for tx in deduped:
        d = _tx_date(tx)
        if not d:
            continue
        is_food_refund = (
            _is_refund(tx)
            and is_food_category(tx.get("final_category"))
            and tx.get("review_status") != "duplicate"
        )
        if not is_food_budget_tx(tx) and not is_food_refund:
            continue
        amt = food_budget_amount(tx)
        if amt is None:
            continue
        if is_food_refund:
            if _iso_week_monday(d) == cur_week:
                week_refunds += amt
            if d[:7] == cur_month:
                month_refunds += amt
            continue
        if _iso_week_monday(d) == cur_week:
            week_exp += amt
        if d[:7] == cur_month:
            month_exp += amt
            month_by_cat[_canonical_cat_of(tx)] += amt

    if budgets.get("refund_mode") == "net":
        week_exp = max(0.0, week_exp - week_refunds)
        month_exp = max(0.0, month_exp - month_refunds)

    wcfg = budgets["weekly"]
    mcfg = budgets["monthly"]
    cat_statuses: dict[str, Any] = {}

    return {
        "reference_date": now_d.isoformat(),
        "iso_week": cur_week,
        "month_key": cur_month,
        "timezone": "Europe/Berlin",
        "week_start": "monday",
        "duplicates_excluded": dup_skipped,
        "weekly": _budget_status(week_exp, wcfg["limit_eur"], wcfg["warn_pct"], wcfg["critical_pct"]),
        "monthly": _budget_status(month_exp, mcfg["limit_eur"], mcfg["warn_pct"], mcfg["critical_pct"]),
        "categories": cat_statuses,
    }


def detect_recurring_expenses(txs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped, _ = _dedupe_txs(txs)
    by_merch: dict[str, list[tuple[dt.date, float, str]]] = defaultdict(list)
    for tx in deduped:
        if not _is_counted_expense(tx):
            continue
        d_s = _tx_date(tx)
        m = (tx.get("extracted_merchant") or tx.get("merchant_display_name") or tx.get("counterparty_name") or "").strip()
        if not d_s or not m or m.lower() in {"abrechnung karte", "unknown", "n/a"}:
            continue
        try:
            d = dt.date.fromisoformat(d_s)
        except ValueError:
            continue
        by_merch[m].append((d, _amount_of(tx), _canonical_cat_of(tx)))

    recurring = []
    for merch, entries in sorted(by_merch.items()):
        if len(entries) < 2:
            continue
        entries.sort(key=lambda x: x[0])
        gaps = [(entries[i][0] - entries[i - 1][0]).days for i in range(1, len(entries))]
        avg_gap = sum(gaps) / len(gaps)
        amts = [e[1] for e in entries]
        avg_amt = sum(amts) / len(amts)
        # Regular monthly (~22-38d) or weekly (~5-9d) cadence with stable amount (<=35% spread)
        if (22 <= avg_gap <= 38 or 5 <= avg_gap <= 9) and (max(amts) - min(amts)) <= max(3.0, avg_amt * 0.35):
            cadence = "monthly" if avg_gap >= 20 else "weekly"
            recurring.append({
                "merchant": merch,
                "category": Counter(e[2] for e in entries).most_common(1)[0][0],
                "cadence": cadence,
                "occurrences": len(entries),
                "avg_amount_eur": round(avg_amt, 2),
                "last_date": entries[-1][0].isoformat(),
                "avg_gap_days": round(avg_gap, 1),
            })
    recurring.sort(key=lambda x: (-x["avg_amount_eur"], x["merchant"]))
    return recurring


def build_report(
    period: str,
    txs: list[dict[str, Any]],
    budgets: dict[str, Any],
    ref_date_iso: str | None = None,
    own_aliases: list[str] | None = None,
) -> dict[str, Any]:
    now_d = dt.date.fromisoformat(ref_date_iso[:10]) if ref_date_iso else _now_berlin().date()
    today_iso = now_d.isoformat()
    cur_week = _iso_week_monday(today_iso)
    cur_month = today_iso[:7]
    deduped, dup_skipped = _dedupe_txs(txs)

    def _slice(pred) -> list[dict[str, Any]]:
        return [t for t in deduped if pred(t)]

    if period == "daily":
        scoped = _slice(lambda t: _tx_date(t) == today_iso)
        label = f"Daily Summary — {today_iso}"
    elif period == "weekly":
        scoped = _slice(lambda t: _tx_date(t) and _iso_week_monday(_tx_date(t)) == cur_week)
        label = f"Weekly Summary — {cur_week} (Mon–Sun)"
    elif period in {"monthly", "income_vs_expense", "categories", "merchants"}:
        scoped = _slice(lambda t: _tx_date(t)[:7] == cur_month)
        label = f"Monthly Summary — {cur_month}"
    elif period == "recurring":
        rec = detect_recurring_expenses(txs)
        lines = ["<b>Recurring Expenses</b>"]
        if not rec:
            lines.append("No regular recurring expenses detected yet.")
        for r in rec[:12]:
            lines.append(f"• {_mask_display(r['merchant'], own_aliases)}: <b>{_fmt_eur(r['avg_amount_eur'])}</b> ({r['cadence']}, {r['occurrences']}x, {r['category']})")
        return {"period": period, "items": rec, "text_html": "\n".join(lines)}
    elif period == "review_summary":
        pending = [t for t in txs if t.get("review_status") == "pending_clarification" or t.get("final_category") == "Uncategorized"]
        confirmed = [t for t in txs if t.get("review_status") in {"user_confirmed", "auto_categorized"}]
        lines = [
            "<b>Transaction Review Summary</b>",
            f"• Total ledger records: <b>{len(txs)}</b>",
            f"• Confirmed / categorized: <b>{len(confirmed)}</b>",
            f"• Pending review / uncategorized: <b>{len(pending)}</b>",
        ]
        return {"period": period, "total": len(txs), "confirmed": len(confirmed), "pending": len(pending), "text_html": "\n".join(lines)}
    else:
        raise ValueError(f"Unsupported report period: {period}")

    expenses = [t for t in scoped if _is_counted_expense(t)]
    incomes = [t for t in scoped if _is_income(t)]
    refunds = [t for t in scoped if _is_refund(t)]
    exp_sum = sum(_amount_of(t) for t in expenses)
    inc_sum = sum(_amount_of(t) for t in incomes)
    ref_sum = sum(_amount_of(t) for t in refunds)

    by_cat: dict[str, float] = defaultdict(float)
    by_merch: dict[str, float] = defaultdict(float)
    for t in expenses:
        amt = _amount_of(t)
        by_cat[_canonical_cat_of(t)] += amt
        m = _mask_display(t.get("extracted_merchant") or t.get("merchant_display_name") or t.get("counterparty_name"), own_aliases)
        by_merch[m] += amt

    top_cats = sorted(by_cat.items(), key=lambda x: -x[1])
    top_merch = sorted(by_merch.items(), key=lambda x: -x[1])
    brep = compute_budget_report(txs, budgets, today_iso)

    lines = [
        f"<b>{label}</b>",
        f"• Expenses: <b>{_fmt_eur(exp_sum)}</b> ({len(expenses)} tx)",
        f"• Income: <b>{_fmt_eur(inc_sum)}</b> | Refunds: {_fmt_eur(ref_sum)}",
        f"• Net (Income − Expenses): <b>{_fmt_eur(inc_sum - exp_sum)}</b>",
    ]
    if period in {"daily", "weekly", "categories", "monthly"} and top_cats:
        lines.append("")
        lines.append("<b>By Category:</b>")
        for c, v in top_cats[:8]:
            pct = (v / exp_sum * 100.0) if exp_sum > 0 else 0.0
            lines.append(f"• {c}: <b>{_fmt_eur(v)}</b> ({pct:.0f}%) {_bar(pct, 8)}")
    if period == "merchants" and top_merch:
        lines.append("")
        lines.append("<b>Top Merchants:</b>")
        for m, v in top_merch[:10]:
            lines.append(f"• {m}: <b>{_fmt_eur(v)}</b>")
    if period == "daily":
        w = brep["weekly"]
        mb = brep["monthly"]
        lines.append(f"\nWeekly Food Budget (groceries &amp; eating out): {_fmt_eur(w['spent_eur'])} / {_fmt_eur(w['limit_eur'])} ({w['utilization_pct']}%) {w['bar']} [{w['status'].upper()}]")
        lines.append(f"Monthly Food Budget (groceries &amp; eating out): {_fmt_eur(mb['spent_eur'])} / {_fmt_eur(mb['limit_eur'])} ({mb['utilization_pct']}%) {mb['bar']} [{mb['status'].upper()}]")
    if period == "weekly":
        w = brep["weekly"]
        lines.append(f"\nWeekly Food Budget (groceries &amp; eating out): {_fmt_eur(w['spent_eur'])} / {_fmt_eur(w['limit_eur'])} ({w['utilization_pct']}%) {w['bar']} [{w['status'].upper()}]")
    if period == "monthly":
        mb = brep["monthly"]
        lines.append(f"\nMonthly Food Budget (groceries &amp; eating out): {_fmt_eur(mb['spent_eur'])} / {_fmt_eur(mb['limit_eur'])} ({mb['utilization_pct']}%) {mb['bar']} [{mb['status'].upper()}]")
    bucket_labels = [
        ("rent", "Rent"),
        ("family", "Family support"),
        ("saved", "Saved / invested"),
        ("lent", "Lent / personal transfer"),
        ("unidentified", "Unidentified bank alerts"),
        ("own_transfer", "Own transfers"),
    ]
    bucket_sums = {k: 0.0 for k, _ in bucket_labels}
    bucket_counts = {k: 0 for k, _ in bucket_labels}
    for t in scoped:
        if str(t.get("payment_direction") or "debit").lower() == "credit":
            continue
        b = spending_bucket(t)
        if b in bucket_sums:
            bucket_sums[b] += _amount_of(t)
            bucket_counts[b] += 1
    lines.append("")
    lines.append("<b>Shown separately from everyday spending:</b>")
    lines.append(f"• Everyday spending: <b>{_fmt_eur(exp_sum)}</b>")
    for key, label in bucket_labels:
        if bucket_counts[key] or key != "own_transfer":
            lines.append(f"• {label}: <b>{_fmt_eur(bucket_sums[key])}</b> ({bucket_counts[key]})")

    if dup_skipped:
        lines.append(f"<i>({dup_skipped} duplicate candidate(s) excluded from totals)</i>")

    return {
        "period": period,
        "label": label,
        "expenses_eur": round(exp_sum, 2),
        "expense_count": len(expenses),
        "income_eur": round(inc_sum, 2),
        "refunds_eur": round(ref_sum, 2),
        "net_eur": round(inc_sum - exp_sum, 2),
        "duplicates_excluded": dup_skipped,
        "by_category": {k: round(v, 2) for k, v in top_cats},
        "by_merchant": {k: round(v, 2) for k, v in top_merch},
        "budget_snapshot": brep,
        "text_html": "\n".join(lines),
    }


def validate_manual_entry(kind: str, amount: float, text: str, category: str | None = None, date_iso: str | None = None) -> dict[str, Any]:
    if kind not in {"expense", "income"}:
        raise ValueError("kind must be 'expense' or 'income'")
    amt = round(float(amount), 2)
    if amt <= 0 or amt > 1_000_000:
        raise ValueError("amount must be > 0 and <= 1,000,000 EUR")
    now = _now_berlin()
    tx_date = date_iso[:10] if date_iso else now.date().isoformat()
    dt.date.fromisoformat(tx_date)
    tx_time = now.strftime("%H:%M:%S")
    note = (mask_sensitive_text(text) or "").strip()
    if kind == "income":
        return {
            "valid": True,
            "kind": "income",
            "payment_direction": "credit",
            "flow_type": "income",
            "amount": amt,
            "currency": "EUR",
            "transaction_date": tx_date,
            "transaction_time": tx_time,
            "final_category": "Income",
            "purpose_note": note or "Manual income",
            "confirmation_html": f"✅ <b>Income ready:</b> {_fmt_eur(amt)} — {note or 'Income'} ({tx_date})",
        }
    cat = _resolve_category_alias(category)
    if not cat:
        first_tok = note.split()[0] if note.split() else ""
        cat = _resolve_category_alias(first_tok) or "Other"
    return {
        "valid": True,
        "kind": "expense",
        "payment_direction": "debit",
        "flow_type": "expense",
        "amount": amt,
        "currency": "EUR",
        "transaction_date": tx_date,
        "transaction_time": tx_time,
        "final_category": cat,
        "purpose_note": note or cat,
        "confirmation_html": f"✅ <b>Expense ready:</b> {_fmt_eur(amt)} — {cat} ({note or 'Manual'}, {tx_date})",
    }


def render_telegram_screen(
    screen: str,
    txs: list[dict[str, Any]],
    budgets: dict[str, Any],
    automation_status: dict[str, Any],
    ref_date_iso: str | None = None,
    own_aliases: list[str] | None = None,
) -> dict[str, Any]:
    s = screen.strip().lower()
    if s in {"dashboard", "📊 dashboard", "/dashboard", "/menu", "menu"}:
        w = build_report("weekly", txs, budgets, ref_date_iso, own_aliases)
        m = build_report("monthly", txs, budgets, ref_date_iso, own_aliases)
        rev = build_report("review_summary", txs, budgets, ref_date_iso, own_aliases)
        wb = w["budget_snapshot"]["weekly"]
        mb = m["budget_snapshot"]["monthly"]
        html = "\n".join([
            "<b>Expense Analyzer Dashboard</b>",
            f"📅 Food budget, week {w['budget_snapshot']['iso_week']}: <b>{_fmt_eur(wb['spent_eur'])}</b> / {_fmt_eur(wb['limit_eur'])} {wb['bar']} ({wb['status'].upper()})",
            f"🗓 Food budget, month {m['budget_snapshot']['month_key']}: <b>{_fmt_eur(mb['spent_eur'])}</b> / {_fmt_eur(mb['limit_eur'])} {mb['bar']} ({mb['status'].upper()})",
            f"💰 Income vs Expenses (month): <b>{_fmt_eur(m['income_eur'])}</b> in / <b>{_fmt_eur(m['expenses_eur'])}</b> out",
            f"🔍 Pending review: <b>{rev['pending']}</b> transaction(s)",
            f"🛡 Auto-categorisation: <b>{'ACTIVE' if (automation_status.get('enabled') and not automation_status.get('global_kill_switch', True)) else 'OFF (Safe Mode)'}</b>",
        ])
    elif s in {"add_expense", "➕ add expense", "/addexpense"}:
        html = "<b>Add Expense</b>\nSend an amount, category, and note:\n<code>12.50 groceries supermarket</code>\n<code>8.90 coffee bakery</code>\nOr upload a Deutsche Bank CSV statement."
    elif s in {"add_income", "💰 add income", "/addincome"}:
        html = "<b>Add Income</b>\nSend:\n<code>/income 1500 salary monthly</code>\n<code>/income 45.00 refund shop</code>"
    elif s in {"review", "🔍 review transactions", "/review"}:
        pending = [t for t in txs if t.get("review_status") == "pending_clarification" or t.get("final_category") == "Uncategorized"]
        lines = [f"<b>Review Queue ({len(pending)} pending)</b>"]
        for t in pending[:8]:
            m = _mask_display(t.get("extracted_merchant") or t.get("counterparty_name"), own_aliases)
            lines.append(f"• <b>#{t.get('id')}</b> | {_tx_date(t)} | <b>{_fmt_eur(_amount_of(t))}</b> | {m}")
        if pending:
            lines.append("\nConfirm with: <code>/clarify &lt;ID&gt; &lt;Category&gt;</code>")
        else:
            lines.append("All transactions are reviewed. 🎉")
        html = "\n".join(lines)
    elif s in {"budgets", "🎯 budgets", "/budgets"}:
        b = compute_budget_report(txs, budgets, ref_date_iso)
        w, mb = b["weekly"], b["monthly"]
        lines = [
            "<b>Food Budgets: groceries &amp; eating out (Europe/Berlin, Mon–Sun)</b>",
            f"• Weekly: <b>{_fmt_eur(w['spent_eur'])}</b> / {_fmt_eur(w['limit_eur'])} ({w['utilization_pct']}%) {w['bar']} — {w['status'].upper()}",
            f"• Monthly: <b>{_fmt_eur(mb['spent_eur'])}</b> / {_fmt_eur(mb['limit_eur'])} ({mb['utilization_pct']}%) {mb['bar']} — {mb['status'].upper()}",
        ]
        for cat, cs in b["categories"].items():
            lines.append(f"  · {cat}: {_fmt_eur(cs['spent_eur'])} / {_fmt_eur(cs['limit_eur'])} ({cs['utilization_pct']}%) {cs['bar']}")
        lines.append("\nUpdate weekly limit: <code>/setbudget 250</code>")
        html = "\n".join(lines)
    elif s in {"reports", "📈 reports", "/reports"}:
        html = build_report("monthly", txs, budgets, ref_date_iso, own_aliases)["text_html"] + "\n\nMore: /today · /week · /month · /merchants · /recurring · /export"
    elif s in {"settings", "⚙️ settings", "/settings"}:
        html = "\n".join([
            "<b>Settings & Safety</b>",
            "• Currency: <b>EUR</b> | Timezone: <b>Europe/Berlin</b> | Week: <b>Mon–Sun</b>",
            f"• Weekly limit: <b>{_fmt_eur(budgets['weekly']['limit_eur'])}</b> | Monthly limit: <b>{_fmt_eur(budgets['monthly']['limit_eur'])}</b>",
            f"• Automation kill switch: <b>{'ON (Safe)' if automation_status.get('global_kill_switch', True) else 'OFF'}</b>",
            "• Confidence scores: <b>Disabled (uncalibrated)</b>",
        ])
    else:
        html = "\n".join([
            "<b>Expense Analyzer — Help</b>",
            "Use the menu buttons below or commands:",
            "• <code>/dashboard</code> — Overview",
            "• <code>12.50 groceries rewe</code> — Add expense",
            "• <code>/income 1500 salary</code> — Add income",
            "• <code>/review</code> · <code>/clarify &lt;ID&gt; &lt;Category&gt;</code> — Review",
            "• <code>/budgets</code> · <code>/setbudget 250</code> — Budgets",
            "• <code>/today</code> · <code>/week</code> · <code>/month</code> · <code>/recurring</code> · <code>/merchants</code> · <code>/export</code>",
        ])
    return {"screen": s, "reply_html": html, "keyboard": TELEGRAM_MENU_BUTTONS}
