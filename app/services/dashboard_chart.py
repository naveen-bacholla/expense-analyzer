"""Dashboard chart rendering for the Telegram dashboard.

Renders one phone-readable PNG with:
  1. This week (Mon-Sun) and this month spending vs budget.
  2. Spending by category this month (top categories, Uncategorized separate).
  3. Daily spending over the last 30 days with average and budget-pace lines.
  4. Monthly totals for the last 6 months.

Privacy: only aggregated amounts and category names are drawn. No counterparties,
IBANs, descriptions or account labels are read into the image.
"""
from __future__ import annotations
from app.services.food_budget import DEFAULT_WEEKLY_BUDGET, DEFAULT_MONTHLY_BUDGET, is_food_budget_tx, is_food_category, food_budget_amount

import calendar
import datetime as dt
import io
from collections import defaultdict
from typing import Any
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyBboxPatch  # noqa: E402

BERLIN = ZoneInfo("Europe/Berlin")

BG = "#F4F6FA"
CARD = "#FFFFFF"
INK = "#1B2430"
MUTED = "#6B7685"
GRID = "#E4E8EF"
BLUE = "#2F6FED"
TEAL = "#1FA6A0"
AMBER = "#F0A202"
RED = "#E5484D"
GREY = "#A7B0BE"
PURPLE = "#7C5CE0"

# Okabe-Ito, colorblind-friendly. Same category keeps the same color.
PALETTE = ["#0072B2", "#E69F00", "#009E73", "#D55E00", "#CC79A7", "#56B4E9", "#F0E442", "#000000"]
CATEGORY_COLORS = {
    "Rent & Housing": "#0072B2",
    "Family support": "#E69F00",
    "Lent / personal transfer": "#009E73",
    "Saved / invested": "#D55E00",
    "Shopping": "#CC79A7",
    "Groceries": "#56B4E9",
    "Mobile / Telecom": "#0072B2",
    "Internet / Utilities": "#E69F00",
    "Health": "#009E73",
    "Dining": "#D55E00",
    "Dining & Coffee": "#CC79A7",
    "Transport": "#56B4E9",
    "Fitness": "#0072B2",
    "Subscriptions": "#E69F00",
    "Uncategorized": "#8A94A6",
    "Unidentified": "#8A94A6",
}

def category_color(name: str) -> str:
    if name in CATEGORY_COLORS:
        return CATEGORY_COLORS[name]
    return PALETTE[sum(ord(ch) for ch in name) % len(PALETTE)]

def amount_intensity(value: float, peak: float) -> str:
    """Sequential blue: light for small amounts, dark for large."""
    if peak <= 0:
        return "#9ECAE1"
    ratio = max(0.0, min(1.0, value / peak))
    if ratio >= 0.66:
        return "#08519C"
    if ratio >= 0.33:
        return "#3182BD"
    return "#9ECAE1"


EXCLUDED_FLOW = {"income", "refund", "reversal", "own_transfer", "third_party_transfer", "transfer"}
CONFIRMED = {"auto_categorized", "user_confirmed"}


def berlin_today() -> dt.date:
    return dt.datetime.now(BERLIN).date()


def _tx_date(tx: dict[str, Any]) -> str:
    for k in ("transaction_date", "effective_date", "booking_date", "value_date"):
        v = tx.get(k)
        if v and len(str(v)) >= 10:
            s = str(v)[:10]
            try:
                dt.date.fromisoformat(s)
                return s
            except ValueError:
                continue
    return ""


def _amount(tx: dict[str, Any]) -> float:
    v = tx.get("amount_base")
    if v is None:
        v = tx.get("amount")
    try:
        return abs(float(v or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _truthy(v: Any) -> bool:
    return v in (True, 1, "1", "true", "TRUE", "True")



def spending_bucket(tx: dict[str, Any]) -> str:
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
    if str(tx.get("flow_type") or "").lower() == "own_transfer" or _truthy(tx.get("is_own_transfer")):
        return "own_transfer"
    return "everyday"


def is_money_out(tx: dict[str, Any]) -> bool:
    """All money out except merged duplicates and genuine own-account transfers. Saved / invested stays included."""
    if str(tx.get("review_status") or "") == "duplicate":
        return False
    if str(tx.get("payment_direction") or "debit").lower() == "credit":
        return False
    if _truthy(tx.get("is_income")):
        return False
    ft = str(tx.get("flow_type") or "").lower()
    if ft in {"income", "refund"}:
        return False
    if spending_bucket(tx) == "saved":
        return True
    if ft == "own_transfer" or _truthy(tx.get("is_own_transfer")):
        return False
    return True


def dash_category(tx: dict[str, Any]) -> str:
    if spending_bucket(tx) == "unidentified":
        return "Unidentified"
    c = str(tx.get("final_category") or "").strip()
    if not c or c == "Uncategorized":
        return "Uncategorized"
    return c

def is_dashboard_expense(tx: dict[str, Any]) -> bool:
    """Same rule as the Telegram text dashboard: flow_type expense and confirmed/auto-categorized."""
    ft = str(tx.get("flow_type") or "").lower()
    if ft != "expense":
        return False
    if _truthy(tx.get("is_own_transfer")) or _truthy(tx.get("is_income")):
        return False
    if spending_bucket(tx) != "everyday":
        return False
    return str(tx.get("review_status") or "") in CONFIRMED


def is_pending_expense(tx: dict[str, Any]) -> bool:
    """Expense still waiting for review (shown separately as Uncategorized / pending)."""
    ft = str(tx.get("flow_type") or "").lower()
    if ft != "expense":
        return False
    if _truthy(tx.get("is_own_transfer")):
        return False
    if spending_bucket(tx) != "everyday":
        return False
    return str(tx.get("review_status") or "") not in CONFIRMED and str(tx.get("review_status") or "") != "excluded_non_expense"


def _category(tx: dict[str, Any]) -> str:
    c = str(tx.get("final_category") or "").strip()
    return c or "Uncategorized"


def _dedupe(txs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen_ids: set[str] = set()
    seen_fp: set[str] = set()
    out = []
    for tx in txs:
        if not isinstance(tx, dict) or tx.get("id") is None:
            continue
        sid = str(tx.get("source_record_id") or "")
        fp = str(tx.get("tx_fingerprint") or "")
        if (sid and sid in seen_ids) or (fp and fp in seen_fp):
            continue
        if sid:
            seen_ids.add(sid)
        if fp:
            seen_fp.add(fp)
        out.append(tx)
    return out


def _num(v: Any, default: float) -> float:
    try:
        f = float(v)
        return f if f > 0 else default
    except (TypeError, ValueError):
        return default


def eur(v: float, decimals: int = 0) -> str:
    s = f"{v:,.{decimals}f}"
    s = s.replace(",", "X").replace(".", ",").replace("X", ".")
    return "€" + s


def _month_add(d: dt.date, months: int) -> dt.date:
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    return dt.date(y, m, 1)


def compute_dashboard_data(
    transactions: list[dict[str, Any]],
    settings: dict[str, Any] | None = None,
    reference_date: str | None = None,
) -> dict[str, Any]:
    settings = settings or {}
    today = dt.date.fromisoformat(reference_date[:10]) if reference_date else berlin_today()
    weekly_limit = _num(settings.get("weekly_budget_limit"), DEFAULT_WEEKLY_BUDGET)
    monthly_limit = _num(settings.get("monthly_budget_limit"), DEFAULT_MONTHLY_BUDGET)

    txs = _dedupe(transactions or [])
    week_start = today - dt.timedelta(days=today.weekday())
    week_end = week_start + dt.timedelta(days=6)
    month_key = today.isoformat()[:7]
    days_in_month = calendar.monthrange(today.year, today.month)[1]

    week_spent = month_spent = 0.0
    month_pending = 0.0
    month_pending_count = 0
    pending_total_count = 0
    month_buckets = {"rent": 0.0, "family": 0.0, "saved": 0.0, "lent": 0.0, "unidentified": 0.0, "own_transfer": 0.0}
    by_cat: dict[str, float] = defaultdict(float)
    by_day: dict[str, float] = defaultdict(float)
    by_month: dict[str, float] = defaultdict(float)

    week_food = month_food = 0.0
    week_food_refunds = month_food_refunds = 0.0
    for tx in txs:
        d = _tx_date(tx)
        if not d:
            continue
        day = dt.date.fromisoformat(d)
        food = is_food_budget_tx(tx)
        food_refund = (
            (str(tx.get("flow_type") or "").lower() in {"refund", "reversal"} or tx.get("is_refund") in (True, 1, "1", "true"))
            and is_food_category(tx.get("final_category"))
            and tx.get("review_status") != "duplicate"
        )
        if food or food_refund:
            food_amt = food_budget_amount(tx) or 0.0
            if food:
                if week_start <= day <= week_end:
                    week_food += food_amt
                if d[:7] == month_key:
                    month_food += food_amt
            else:
                if week_start <= day <= week_end:
                    week_food_refunds += food_amt
                if d[:7] == month_key:
                    month_food_refunds += food_amt
        if d[:7] == month_key and str(tx.get("review_status") or "") != "duplicate" and str(tx.get("payment_direction") or "debit").lower() != "credit":
            b = spending_bucket(tx)
            if b in month_buckets:
                month_buckets[b] += _amount(tx)
        if not is_money_out(tx):
            continue
        amt = _amount(tx)
        if week_start <= day <= week_end:
            week_spent += amt
        if d[:7] == month_key:
            month_spent += amt
            by_cat[dash_category(tx)] += amt
        by_day[d] += amt
        by_month[d[:7]] += amt

    if str(settings.get("refund_mode") or "separate").lower() == "net":
        week_food = max(0.0, week_food - week_food_refunds)
        month_food = max(0.0, month_food - month_food_refunds)

    # Every category with payments this month, largest first.
    cats = sorted(by_cat.items(), key=lambda kv: (-kv[1], kv[0]))

    days = [today - dt.timedelta(days=i) for i in range(29, -1, -1)]
    daily = [(d, by_day.get(d.isoformat(), 0.0)) for d in days]
    daily_avg = sum(v for _, v in daily) / 30.0

    months = []
    first = dt.date(today.year, today.month, 1)
    for i in range(5, -1, -1):
        m = _month_add(first, -i)
        months.append((m, by_month.get(m.isoformat()[:7], 0.0)))

    return {
        "today": today,
        "week_start": week_start,
        "week_end": week_end,
        "weekly_limit": weekly_limit,
        "monthly_limit": monthly_limit,
        "week_spent": round(week_spent, 2),
        "month_spent": round(month_spent, 2),
        "week_food": round(week_food, 2),
        "month_food": round(month_food, 2),
        "month_pending": round(month_pending, 2),
        "month_pending_count": month_pending_count,
        "pending_total_count": pending_total_count,
        "days_in_month": days_in_month,
        "categories": [(k, round(v, 2)) for k, v in cats],
        "daily": daily,
        "daily_avg": daily_avg,
        "months": months,
        "month_buckets": {k: round(v, 2) for k, v in month_buckets.items()},
    }


def _status_color(spent: float, limit: float) -> str:
    if limit <= 0:
        return BLUE
    pct = spent / limit
    if pct >= 1.0:
        return RED
    if pct >= 0.8:
        return AMBER
    return TEAL


def _card(fig, x, y, w, h):
    fig.patches.append(
        FancyBboxPatch(
            (x, y), w, h,
            boxstyle="round,pad=0,rounding_size=0.012",
            transform=fig.transFigure, facecolor=CARD, edgecolor=GRID, linewidth=1.0,
            mutation_aspect=fig.get_figheight() / fig.get_figwidth(), zorder=-1,
        )
    )


def _style_axis(ax):
    ax.set_facecolor(CARD)
    for s in ax.spines.values():
        s.set_visible(False)
    ax.tick_params(colors=MUTED, labelsize=11, length=0)


def render_dashboard_png(
    transactions: list[dict[str, Any]],
    settings: dict[str, Any] | None = None,
    reference_date: str | None = None,
) -> bytes:
    data = compute_dashboard_data(transactions, settings, reference_date)
    today: dt.date = data["today"]

    plt.rcParams.update({"font.family": "DejaVu Sans"})
    fig = plt.figure(figsize=(9, 16.2), dpi=120, facecolor=BG)

    # Header
    fig.text(0.06, 0.972, "Expense Dashboard", fontsize=28, fontweight="bold", color=INK, va="top")
    fig.text(
        0.06, 0.945,
        today.strftime("%A, %d %b %Y") + "  ·  Europe/Berlin",
        fontsize=13, color=MUTED, va="top",
    )

    # ---- 1. Budget progress ----
    _card(fig, 0.04, 0.775, 0.92, 0.15)
    fig.text(0.07, 0.912, "Food budget · groceries & eating out", fontsize=17, fontweight="bold", color=INK, va="top")
    ax = fig.add_axes([0.07, 0.79, 0.86, 0.095])
    _style_axis(ax)
    rows = [
        ("This week", data["week_food"], data["weekly_limit"], "total " + eur(data["week_spent"], 2)),
        ("This month", data["month_food"], data["monthly_limit"], "total " + eur(data["month_spent"], 2)),
    ]
    ax.set_xlim(0, 1)
    ax.set_ylim(-0.6, 1.6)
    ax.set_xticks([])
    ax.set_yticks([])
    for i, (label, spent, limit, sub) in enumerate(rows):
        y = 1 - i
        pct = (spent / limit) if limit > 0 else 0.0
        color = "#08519C"
        ax.barh(y, 1.0, height=0.34, color=GRID, left=0, zorder=1)
        ax.barh(y, min(pct, 1.0), height=0.34, color=color, left=0, zorder=2)
        ax.text(0, y + 0.30, f"{label}  ·  {sub}", fontsize=13, color=INK, va="bottom", fontweight="bold")
        right = f"{eur(spent, 2)} / {eur(limit, 2)}"
        ax.text(1.0, y + 0.30, right, fontsize=13, color=color, va="bottom", ha="right", fontweight="bold")

    # ---- 2. Categories ----
    _card(fig, 0.04, 0.525, 0.92, 0.235)
    fig.text(0.07, 0.747, "Spending by category · " + today.strftime("%B"), fontsize=17, fontweight="bold", color=INK, va="top")
    ax = fig.add_axes([0.27, 0.545, 0.62, 0.17])
    _style_axis(ax)
    cats = data["categories"]
    if cats:
        labels = [c for c, _ in cats][::-1]
        vals = [v for _, v in cats][::-1]
        colors = [category_color(c) for c in labels]
        ax.barh(range(len(vals)), vals, color=colors, height=0.62, zorder=2)
        ax.set_yticks(range(len(vals)))
        ax.set_yticklabels(labels, fontsize=12, color=INK)
        mx = max(vals) or 1.0
        ax.set_xlim(0, mx * 1.42)
        ax.set_xticks([])
        confirmed_total = sum(v for c, v in cats if c != "Pending review") or 1.0
        for i, (v, c) in enumerate(zip(vals, labels)):
            txt = f"{eur(v, 2)}"
            ax.text(v + mx * 0.02, i, txt, va="center", fontsize=11, color=INK)
    else:
        ax.set_xticks([])
        ax.set_yticks([])
        ax.text(0.5, 0.5, "No categorized spending this month yet", ha="center", va="center", fontsize=13, color=MUTED, transform=ax.transAxes)

    # ---- 3. Daily spending ----
    _card(fig, 0.04, 0.275, 0.92, 0.235)
    fig.text(0.07, 0.497, "Daily spending · last 30 days", fontsize=17, fontweight="bold", color=INK, va="top")
    ax = fig.add_axes([0.10, 0.30, 0.83, 0.165])
    _style_axis(ax)
    daily = data["daily"]
    xs = list(range(len(daily)))
    vals = [v for _, v in daily]
    peak = max(vals) if vals else 0
    ax.bar(xs, vals, color=[amount_intensity(v, peak) for v in vals], width=0.72, zorder=2)
    avg = data["daily_avg"]
    pace = data["monthly_limit"] / data["days_in_month"] if data["days_in_month"] else 0
    if avg > 0:
        ax.axhline(avg, color=PURPLE, linestyle="--", linewidth=1.6, zorder=3, label=f"Daily average {eur(avg, 2)}")
    ax.set_xlim(-0.7, len(xs) - 0.3)
    top = max(vals + [avg, 1.0])
    ax.set_ylim(0, top * 1.25)
    ticks = [i for i in xs if i % 5 == 0 or i == len(xs) - 1]
    ax.set_xticks(ticks)
    ax.set_xticklabels([daily[i][0].strftime("%d %b") for i in ticks], fontsize=10)
    ax.yaxis.grid(True, color=GRID, zorder=0)
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: eur(v)))
    leg = ax.legend(loc="upper left", frameon=False, fontsize=10, ncol=2)
    for t in leg.get_texts():
        t.set_color(INK)

    # ---- 4. Last 6 months ----
    _card(fig, 0.04, 0.045, 0.92, 0.215)
    fig.text(0.07, 0.247, "Monthly spending · last 6 months", fontsize=17, fontweight="bold", color=INK, va="top")
    ax = fig.add_axes([0.10, 0.075, 0.83, 0.14])
    _style_axis(ax)
    months = data["months"]
    mvals = [v for _, v in months]
    mpeak = max(mvals) if mvals else 0
    mcolors = [amount_intensity(v, mpeak) for v in mvals]
    ax.bar(range(len(mvals)), mvals, color=mcolors, width=0.6, zorder=2)
    top = max(mvals + [1.0])
    ax.set_ylim(0, top * 1.3)
    ax.set_xticks(range(len(mvals)))
    ax.set_xticklabels([m.strftime("%b") for m, _ in months], fontsize=11)
    ax.yaxis.grid(True, color=GRID, zorder=0)
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: eur(v)))
    for i, v in enumerate(mvals):
        ax.text(i, v + top * 0.03, eur(v), ha="center", va="bottom", fontsize=10, color=INK)

    bucket_labels = [("rent", "Rent"), ("family", "Family support"), ("saved", "Saved / invested"), ("lent", "Lent / personal transfer"), ("unidentified", "Unidentified")]
    bucket_bits = []
    for key, label in bucket_labels:
        val = float((data.get("month_buckets") or {}).get(key) or 0)
        if val:
            bucket_bits.append(f"{label} {eur(val)}")

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BG)
    plt.close(fig)
    return buf.getvalue()
