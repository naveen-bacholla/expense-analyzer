"""Price-change alerts dedupe per recurring series and amount event, not ISO week."""
from __future__ import annotations

import datetime as dt
from pathlib import Path

from app.services.notification_hub import NotificationHub


class _FakeRecurring:
    def __init__(self, alerts):
        self.alerts = alerts

    def get_overview(self, day_key):
        return {"active_series": [], "upcoming_7d": [], "price_alerts": self.alerts, "text_html": ""}


def _alert(series_id="rec:example", baseline=10.0, last=15.0):
    return {
        "series_id": series_id,
        "merchant_name": "Example Merchant",
        "baseline_amount_eur": baseline,
        "last_amount_eur": last,
        "price_change_pct": 50.0,
    }


def test_same_price_change_not_requeued_across_iso_week(tmp_path: Path) -> None:
    hub = NotificationHub(tmp_path / "expense_app.sqlite")
    rec = _FakeRecurring([_alert()])
    # Saturday 2026-12-26 is ISO week 52; Monday 2026-12-28 is ISO week 53.
    first = hub.build_and_queue_due_digests([], {}, now_utc=dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc), recurring_engine=rec)
    second = hub.build_and_queue_due_digests([], {}, now_utc=dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc), recurring_engine=rec)
    price_first = [k for k in first["newly_queued"] if k.startswith("price_change:")]
    price_second = [k for k in second["newly_queued"] if k.startswith("price_change:")]
    assert len(price_first) == 1
    assert price_second == []
    assert "2026-W" not in price_first[0]
    assert price_first[0].endswith(":10.00:15.00")


def test_new_amount_event_is_queued_again(tmp_path: Path) -> None:
    hub = NotificationHub(tmp_path / "expense_app.sqlite")
    first = hub.build_and_queue_due_digests(
        [], {}, now_utc=dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc), recurring_engine=_FakeRecurring([_alert(last=15.0)])
    )
    changed = hub.build_and_queue_due_digests(
        [], {}, now_utc=dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc), recurring_engine=_FakeRecurring([_alert(last=18.0)])
    )
    assert len([k for k in first["newly_queued"] if k.startswith("price_change:")]) == 1
    assert len([k for k in changed["newly_queued"] if k.startswith("price_change:")]) == 1
