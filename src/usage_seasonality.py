import calendar
from datetime import UTC, date, datetime, timedelta
from math import isfinite

from .uk_time import UK_TIMEZONE, is_complete_usage_day, latest_complete_local_day, sample_start_utc

USAGE_ARCHIVE_DAYS = 5 * 366
SEASONAL_COMPARISON_DAYS = 28
MIN_COMPARISON_COVERAGE_DAYS = 24


def build_daily_usage_archive(samples: list[dict]) -> list[dict]:
    """Collapse distinct half-hourly consumption records into GB days."""
    by_start = {}
    for sample in samples:
        start = sample_start_utc(sample)
        if start is None:
            continue
        try:
            consumption = float(sample.get("consumption"))
        except (TypeError, ValueError):
            continue
        if not isfinite(consumption):
            continue
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        by_start[start.astimezone(UTC)] = consumption

    totals = {}
    for start, consumption in by_start.items():
        day_key = start.astimezone(UK_TIMEZONE).date().isoformat()
        day = totals.setdefault(day_key, {"date": day_key, "kwh": 0.0, "sample_count": 0})
        day["kwh"] += consumption
        day["sample_count"] += 1
    return [totals[day] for day in sorted(totals)]


def merge_daily_usage_archive(cached_archive, fresh_archive, now=None):
    now = now or datetime.now(UTC)
    cutoff = now.astimezone(UK_TIMEZONE).date() - timedelta(days=USAGE_ARCHIVE_DAYS)
    by_date = {}
    for record in [*(cached_archive or []), *(fresh_archive or [])]:
        try:
            day = date.fromisoformat(record.get("date", ""))
            kwh = float(record.get("kwh"))
        except (TypeError, ValueError):
            continue
        if not isfinite(kwh):
            continue
        if day >= cutoff and should_replace_daily_usage(by_date.get(day, {}), record):
            by_date[day] = {"date": day.isoformat(), "kwh": kwh,
                           **{key: record[key] for key in (
                               "energy_cost_gbp", "matched_kwh", "sample_count", "missing_rate_count"
                           ) if key in record}}
    return [by_date[day] for day in sorted(by_date)]


def should_replace_daily_usage(previous, fresh):
    previous_count = previous.get("sample_count", 0)

    sample_count = fresh.get("sample_count", 0)
    if sample_count < previous_count:
        return False
    if sample_count == previous_count and "energy_cost_gbp" in previous:
        if (previous.get("total_cost_gbp") is not None and fresh.get("total_cost_gbp") is None
                and previous.get("missing_rate_count", 0) == 0):
            return False
        return (
            "energy_cost_gbp" in fresh
            and fresh.get("missing_rate_count", 0) <= previous.get("missing_rate_count", 0)
        )
    return True


def strongest_days(*groups):
    by_date = {}
    for group in groups:
        for day in group:
            key = day["date"]
            if should_replace_daily_usage(by_date.get(key, {}), day):
                by_date[key] = day
    return by_date


def build_seasonal_usage_insight(daily_archive, synced_at):
    latest_complete = latest_complete_local_day(synced_at)
    by_date = _parse_archive(daily_archive, latest_complete)
    if not by_date:
        return _empty("Seasonal history will appear after usage has been refreshed.")

    monthly = _build_monthly_series(by_date)
    latest_day = latest_complete or max(by_date)
    recent_start = latest_day - timedelta(days=SEASONAL_COMPARISON_DAYS - 1)
    previous_start = _shift_year(recent_start, -1)
    previous_end = _shift_year(latest_day, -1)
    recent_values = _window_values(by_date, recent_start, latest_day)
    previous_values = _window_values(by_date, previous_start, previous_end)

    recent_average = _average(recent_values)
    previous_average = _average(previous_values)
    comparison_pct = None
    if (
        len(recent_values) >= MIN_COMPARISON_COVERAGE_DAYS
        and len(previous_values) >= MIN_COMPARISON_COVERAGE_DAYS
        and previous_average
    ):
        comparison_pct = ((recent_average - previous_average) / previous_average) * 100

    annual_start = latest_day - timedelta(days=364)
    annual_values = _window_values(by_date, annual_start, latest_day)
    annual_average = _average(annual_values)
    coverage_days = len(annual_values)
    coverage_text = f"{coverage_days} complete days in the last year"
    if comparison_pct is None:
        comparison_text = "Available after a matching period last year"
    else:
        direction = "higher" if comparison_pct > 1 else "lower" if comparison_pct < -1 else "similar"
        comparison_text = f"{abs(comparison_pct):.0f}% {direction} than the same period last year"

    return {
        "summary": comparison_text,
        "recent_average_text": "—" if recent_average is None else f"{recent_average:.2f} kWh/day",
        "year_comparison_text": "—" if comparison_pct is None else f"{comparison_pct:+.1f}%",
        "annual_average_text": "—" if annual_average is None else f"{annual_average:.2f} kWh/day",
        "annual_average": annual_average,
        "coverage_text": coverage_text,
        "comparison_pct": comparison_pct,
        "chart_points": [month["average_kwh"] for month in monthly],
        "chart_dates": [month["month_start"] for month in monthly],
        "chart_months": monthly,
    }


def _parse_archive(daily_archive, latest_complete):
    by_date = {}
    for record in daily_archive or []:
        try:
            day = date.fromisoformat(record.get("date", ""))
            kwh = float(record.get("kwh"))
        except (TypeError, ValueError):
            continue
        if not isfinite(kwh):
            continue
        if "sample_count" in record and not is_complete_usage_day(record["date"], record["sample_count"]):
            continue
        if latest_complete is None or day <= latest_complete:
            by_date[day] = kwh
    return by_date


def _build_monthly_series(by_date):
    grouped = {}
    for day, value in sorted(by_date.items()):
        grouped.setdefault((day.year, day.month), []).append(value)

    monthly = []
    first = min(by_date)
    last = max(by_date)
    for ordinal in range(max(first.year * 12 + first.month - 1, last.year * 12 + last.month - 60),
                         last.year * 12 + last.month):
        year, month = divmod(ordinal, 12)
        month += 1
        values = grouped.get((year, month), [])
        expected_days = calendar.monthrange(year, month)[1]
        monthly.append({
            "month_start": date(year, month, 1).isoformat(),
            "average_kwh": _average(values),
            "day_count": len(values),
            "expected_days": expected_days,
        })
    return monthly


def _window_values(by_date, start, end):
    return [value for day, value in by_date.items() if start <= day <= end]


def _average(values):
    return sum(values) / len(values) if values else None


def _shift_year(day, offset):
    try:
        return day.replace(year=day.year + offset)
    except ValueError:
        return day.replace(year=day.year + offset, day=28)


def _empty(summary):
    return {
        "summary": summary,
        "recent_average_text": "—",
        "year_comparison_text": "—",
        "annual_average_text": "—",
        "annual_average": None,
        "coverage_text": "No complete seasonal history yet",
        "comparison_pct": None,
        "chart_points": [],
        "chart_dates": [],
        "chart_months": [],
    }
