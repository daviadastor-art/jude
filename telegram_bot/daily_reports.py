"""Timezone-safe daily reporting calendar for Syria."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

SYRIA_TIMEZONE = ZoneInfo("Asia/Damascus")


def report_period(report_date=None, now=None):
    """Return (date, UTC start, UTC exclusive end) for a complete Syria day.

    When no date is supplied, select the most recently completed local calendar day.
    Converting each local midnight independently also handles daylight-saving changes.
    """
    local_now = (now or datetime.now(SYRIA_TIMEZONE)).astimezone(SYRIA_TIMEZONE)
    selected_date = report_date or (local_now.date() - timedelta(days=1))
    start_local = datetime.combine(selected_date, datetime.min.time(), tzinfo=SYRIA_TIMEZONE)
    end_local = datetime.combine(selected_date + timedelta(days=1), datetime.min.time(), tzinfo=SYRIA_TIMEZONE)
    return selected_date, start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def next_syria_midnight(now=None):
    """Return the next local midnight in Asia/Damascus as an aware datetime."""
    local_now = (now or datetime.now(SYRIA_TIMEZONE)).astimezone(SYRIA_TIMEZONE)
    next_date = local_now.date() + timedelta(days=1)
    return datetime.combine(next_date, datetime.min.time(), tzinfo=SYRIA_TIMEZONE)
