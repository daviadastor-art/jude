from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parents[1]))

from telegram_bot.daily_reports import next_syria_midnight, report_period


def test_report_period_is_previous_completed_syria_day():
    # 20:59 UTC equals 23:59 in Damascus in winter, before the local date changes.
    now = datetime(2026, 12, 13, 20, 59, 15, tzinfo=timezone.utc)
    report_date, start_utc, end_utc = report_period(now=now)

    assert report_date == date(2026, 12, 12)
    assert start_utc == datetime(2026, 12, 11, 21, 0, tzinfo=timezone.utc)
    assert end_utc == datetime(2026, 12, 12, 21, 0, tzinfo=timezone.utc)
    assert start_utc <= datetime(2026, 12, 12, 20, 59, 59, tzinfo=timezone.utc) < end_utc
    assert start_utc <= end_utc - timedelta(microseconds=1) < end_utc
    assert end_utc == datetime(2026, 12, 12, 21, 0, tzinfo=timezone.utc)  # Exclusive end.


def test_next_syria_midnight_is_local_midnight():
    now = datetime(2026, 12, 13, 19, 0, tzinfo=timezone.utc)  # 22:00 Damascus
    result = next_syria_midnight(now)

    assert result.isoformat() == '2026-12-14T00:00:00+03:00'
    assert result.astimezone(timezone.utc) == datetime(2026, 12, 13, 21, 0, tzinfo=timezone.utc)


def test_daily_report_uses_explicit_timestamp_bounds_not_database_current_date():
    source = (Path(__file__).parents[1] / 'telegram_bot' / 'main.py').read_text()
    start = source.index('async def generate_daily_report(')
    end = source.index('async def check_agent_balance_and_alert(', start)
    report_source = source[start:end]

    assert 'created_at >= %s AND created_at < %s' in report_source
    assert 'reviewed_at >= %s AND reviewed_at < %s' in report_source
    assert 'CURRENT_DATE' not in report_source
    assert 'created_at::date' not in report_source
