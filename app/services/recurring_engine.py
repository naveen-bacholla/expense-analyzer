"""Phase 0.4.0 — Persistent Recurring Payments & Upcoming Bills Engine.

Detects weekly, biweekly, monthly, and quarterly recurring payments; tracks confirmed/dismissed
statuses in isolated app_state/expense_app.sqlite; predicts next due dates, upcoming bills
within 7 days, overdue bills, and price-change alerts (>10% or >=€2).
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from app.services.expense_app import (
    DEFAULT_STATE_DB,
    _amount_of,
    _canonical_cat_of,
    _dedupe_txs,
    _fmt_eur,
    _is_counted_expense,
    _mask_display,
    _now_berlin,
    _tx_date,
)
from app.services.normalizer import normalize_text

CADENCE_DAYS = {"weekly": 7, "biweekly": 14, "monthly": 30, "quarterly": 91}


def _classify_cadence(avg_gap: float) -> str | None:
    if 5 <= avg_gap <= 9:
        return "weekly"
    if 12 <= avg_gap <= 16:
        return "biweekly"
    if 22 <= avg_gap <= 38:
        return "monthly"
    if 80 <= avg_gap <= 105:
        return "quarterly"
    return None


class RecurringEngine:
    def __init__(self, db_path: Path = DEFAULT_STATE_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS recurring_series (
                    series_id TEXT PRIMARY KEY,
                    merchant_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    cadence TEXT NOT NULL,
                    occurrences INTEGER NOT NULL,
                    baseline_amount_eur REAL NOT NULL,
                    last_amount_eur REAL NOT NULL,
                    price_change_pct REAL NOT NULL DEFAULT 0.0,
                    last_date TEXT NOT NULL,
                    next_expected_date TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'detected',
                    updated_at TEXT NOT NULL
                );
                """
            )

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.db_path))
        c.row_factory = sqlite3.Row
        return c

    def sync_from_transactions(self, txs: list[dict[str, Any]], ref_date_iso: str | None = None, own_aliases: list[str] | None = None) -> dict[str, Any]:
        today = dt.date.fromisoformat(ref_date_iso[:10]) if ref_date_iso else _now_berlin().date()
        deduped, _ = _dedupe_txs(txs)
        by_merch: dict[str, list[tuple[dt.date, float, str, str]]] = defaultdict(list)

        for tx in deduped:
            if not _is_counted_expense(tx):
                continue
            ds = _tx_date(tx)
            disp = _mask_display(tx.get("extracted_merchant") or tx.get("merchant_display_name") or tx.get("counterparty_name"), own_aliases)
            key = normalize_text(disp)
            if not ds or not key or key in {"abrechnung karte", "unknown", "n/a"}:
                continue
            try:
                d = dt.date.fromisoformat(ds)
            except ValueError:
                continue
            by_merch[key].append((d, _amount_of(tx), _canonical_cat_of(tx), disp))

        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        detected = []
        with self._conn() as c:
            for key, entries in sorted(by_merch.items()):
                if len(entries) < 2:
                    continue
                entries.sort(key=lambda x: x[0])
                gaps = [(entries[i][0] - entries[i - 1][0]).days for i in range(1, len(entries))]
                avg_gap = sum(gaps) / len(gaps)
                cadence = _classify_cadence(avg_gap)
                if not cadence:
                    continue
                amts = [e[1] for e in entries]
                baseline = sum(amts[:-1]) / len(amts[:-1]) if len(amts) >= 2 else amts[0]
                last_amt = amts[-1]
                # Keep series only if reasonably consistent (<=50% swing)
                if baseline > 0 and abs(last_amt - baseline) / baseline > 0.50:
                    continue
                pct_chg = round(((last_amt - baseline) / baseline) * 100.0, 1) if baseline > 0 else 0.0
                last_d = entries[-1][0]
                next_d = last_d + dt.timedelta(days=CADENCE_DAYS[cadence])
                cat = Counter(e[2] for e in entries).most_common(1)[0][0]
                disp_name = entries[-1][3]
                sid = f"rec:{key}"
                existing = c.execute("SELECT status FROM recurring_series WHERE series_id=?", (sid,)).fetchone()
                status = existing["status"] if existing else "detected"
                c.execute(
                    """
                    INSERT INTO recurring_series (
                        series_id, merchant_name, category, cadence, occurrences,
                        baseline_amount_eur, last_amount_eur, price_change_pct,
                        last_date, next_expected_date, status, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(series_id) DO UPDATE SET
                        merchant_name=excluded.merchant_name, category=excluded.category,
                        cadence=excluded.cadence, occurrences=excluded.occurrences,
                        baseline_amount_eur=excluded.baseline_amount_eur,
                        last_amount_eur=excluded.last_amount_eur,
                        price_change_pct=excluded.price_change_pct,
                        last_date=excluded.last_date,
                        next_expected_date=excluded.next_expected_date,
                        updated_at=excluded.updated_at
                    """,
                    (sid, disp_name, cat, cadence, len(entries), round(baseline, 2), round(last_amt, 2), pct_chg, last_d.isoformat(), next_d.isoformat(), status, now_iso),
                )
                detected.append(sid)

        return self.get_overview(today.isoformat())

    def set_status(self, series_id: str, status: str) -> dict[str, Any]:
        if status not in {"detected", "confirmed", "dismissed"}:
            raise ValueError("status must be detected, confirmed, or dismissed")
        with self._conn() as c:
            c.execute("UPDATE recurring_series SET status=?, updated_at=? WHERE series_id=?", (status, dt.datetime.now(dt.timezone.utc).isoformat(), series_id))
            row = c.execute("SELECT * FROM recurring_series WHERE series_id=?", (series_id,)).fetchone()
            if not row:
                raise ValueError(f"Series '{series_id}' not found")
            return dict(row)

    def get_overview(self, ref_date_iso: str | None = None) -> dict[str, Any]:
        today = dt.date.fromisoformat(ref_date_iso[:10]) if ref_date_iso else _now_berlin().date()
        with self._conn() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM recurring_series WHERE status != 'dismissed' ORDER BY next_expected_date").fetchall()]
        upcoming = []
        overdue = []
        price_alerts = []
        for r in rows:
            nd = dt.date.fromisoformat(r["next_expected_date"])
            delta = (nd - today).days
            r["days_until_due"] = delta
            r["avg_amount_eur"] = r["last_amount_eur"]
            if 0 <= delta <= 7:
                upcoming.append(r)
            elif delta < 0:
                overdue.append(r)
            if abs(r["price_change_pct"]) >= 10.0 and abs(r["last_amount_eur"] - r["baseline_amount_eur"]) >= 2.0:
                price_alerts.append(r)

        lines = [f"<b>🔁 Recurring Payments ({len(rows)} active)</b>"]
        if upcoming:
            lines.append("<b>Due within 7 days:</b>")
            for u in upcoming[:6]:
                lines.append(f"• {u['merchant_name']}: <b>{_fmt_eur(u['last_amount_eur'])}</b> in {u['days_until_due']}d ({u['next_expected_date']})")
        if price_alerts:
            lines.append("<b>Price changes detected:</b>")
            for p in price_alerts[:5]:
                lines.append(f"• {p['merchant_name']}: {_fmt_eur(p['baseline_amount_eur'])} → <b>{_fmt_eur(p['last_amount_eur'])}</b> ({p['price_change_pct']:+.1f}%)")
        if not upcoming and not price_alerts and rows:
            for r in rows[:6]:
                lines.append(f"• {r['merchant_name']}: {_fmt_eur(r['last_amount_eur'])} ({r['cadence']}, next {r['next_expected_date']})")
        if not rows:
            lines.append("No recurring payments detected yet.")

        return {
            "reference_date": today.isoformat(),
            "active_series": rows,
            "upcoming_7d": upcoming,
            "overdue": overdue,
            "price_alerts": price_alerts,
            "text_html": "\n".join(lines),
        }
