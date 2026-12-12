import calendar
from collections import deque
from datetime import UTC, date, datetime, timedelta
from math import isfinite

from .price_bands import (
    HIGH_PRICE_THRESHOLD_GBP,
    LOW_PRICE_THRESHOLD_GBP,
    PRICE_BAND_VERSION,
    format_price_threshold,
)
from .price_formatting import format_unit_price_pence
from .uk_time import (
    UK_TIMEZONE,
    expected_half_hours_for_local_day,
    is_complete_usage_day,
    latest_complete_local_day,
    sample_start_utc,
)
from .usage_seasonality import build_seasonal_usage_insight, strongest_days

RECENT_SUMMARY_DAYS = 30

USAGE_BANDS = (
    ("Overnight", 0, 6),
    ("Morning", 6, 12),
    ("Afternoon", 12, 17),
    ("Evening", 17, 22),
    ("Late evening", 22, 24),
)


def build_usage_insight_data(samples: list[dict], synced_at: str | None):
    return _build_usage_insight_data(_parse_samples(samples), synced_at)


def _build_usage_insight_data(parsed_samples, synced_at):
    if not parsed_samples:
        return _empty("No usage samples available yet.")

    daily_totals = {}
    daily_sample_counts = {}
    for sample in parsed_samples:
        day_key = sample["day_key"]
        daily_totals[day_key] = daily_totals.get(day_key, 0.0) + sample["consumption"]
        daily_sample_counts[day_key] = daily_sample_counts.get(day_key, 0) + 1

    sorted_days = sorted(daily_totals.items(), key=lambda x: x[0])
    day_keys = [day for day, _ in sorted_days]
    values = [value for _day, value in sorted_days]
    complete_days = _get_complete_days(sorted_days, daily_sample_counts, synced_at)
    complete_values = [value for _day, value in complete_days]
    last = date.fromisoformat(day_keys[-1])
    span = min(RECENT_SUMMARY_DAYS, (last - date.fromisoformat(day_keys[0])).days + 1)
    dates = [(last - timedelta(days=i)).isoformat() for i in reversed(range(span))]
    complete = dict(complete_days)
    rolling = build_rolling_average([complete.get(day) for day in dates])

    chart = {
        "chart_points": [daily_totals.get(day) for day in dates],
        "chart_counts": daily_sample_counts,
        "chart_dates": dates,
        "chart_rolling_average": rolling,
    }
    if len(complete_values) < 7:
        return {**_empty("Daily averages need at least seven complete days."), **chart}

    recent_complete_values = complete_values[-RECENT_SUMMARY_DAYS:]
    avg_daily = sum(recent_complete_values) / len(recent_complete_values)
    trend_pct = _get_seven_day_trend_pct(complete_values)

    data_coverage = "high" if len(values) >= 60 else "medium" if len(values) >= 21 else "low"
    based_on = f" Latest complete day: {complete_days[-1][0]}."
    coverage_note = " Data coverage: low." if data_coverage == "low" else ""
    if trend_pct is None:
        reason = ("Seven-day trend needs 14 complete days of data." if len(complete_days) < 14
                  else "No percentage change from a zero baseline.")
        summary = f"{reason}{based_on}{coverage_note}"
    else:
        summary = (
            f"Consumption is {'rising' if trend_pct > 1 else 'falling' if trend_pct < -1 else 'steady'} over the latest seven complete days."
            f"{based_on}{coverage_note}"
        )

    return {
        "summary": summary,
        "recent_complete_days": len(recent_complete_values),
        "latest_complete_day": complete_days[-1][0],
        "avg_text": f"{avg_daily:.2f} kWh/day",
        "trend_text": "—" if trend_pct is None else f"{trend_pct:+.1f}%",
        "monthly_text": f"{(avg_daily * 30.0):.0f} kWh",
        "avg_daily_kwh": avg_daily,
        **chart,
        "trend_pct": trend_pct or 0.0,
    }


def _empty(summary: str):
    return {
        "summary": summary,
        "avg_text": "—",
        "avg_daily_kwh": None,
        "trend_text": "—",
        "monthly_text": "—",
        "chart_points": [],
        "chart_dates": [],
        "chart_rolling_average": [],
        "trend_pct": 0.0,
    }


def build_rolling_average(values: list[float], window_size: int = 7) -> list[float]:
    if window_size <= 0:
        raise ValueError("window_size must be positive")

    rolling = []
    for index in range(len(values)):
        window = values[max(0, index - window_size + 1):index + 1]
        rolling.append(None if None in window else sum(window) / len(window))
    return rolling


def build_usage_pattern_insights(samples: list[dict], daily_costs: list[dict] | None = None):
    parsed_samples = _parse_samples(samples)
    return _build_usage_pattern_insights(parsed_samples, daily_costs)


def build_usage_dashboard_data(samples, synced_at, daily_costs=None, daily_archive=None):
    """Build all Usage workspace presentation data from one normalized sample pass."""
    parsed_samples = _parse_samples(samples)
    insight = _build_usage_insight_data(parsed_samples, synced_at)
    matched = sorted(
        (day for day in (daily_costs or []) if is_complete_usage_day(
            day.get("date"), day.get("sample_count", 0), synced_at)),
        key=lambda day: day["date"],
    )
    insight.update(_build_usage_pattern_insights(parsed_samples, matched[-RECENT_SUMMARY_DAYS:]))
    best_days = list(strongest_days(daily_archive or [], daily_costs or []).values())
    trailing_rate = build_trailing_paid_rate(best_days, synced_at)
    insight["average_unit_text"] = trailing_rate["text"]
    insight["average_unit_detail"] = trailing_rate["detail"]
    insight["seasonal"] = build_seasonal_usage_insight(daily_archive or [], synced_at)
    insight["paid_rate_history"] = build_paid_rate_history(best_days, synced_at)
    insight["paid_rate_presentation"] = build_paid_rate_presentation(insight["paid_rate_history"])
    return insight


def build_paid_rate_presentation(history):
    """Prepare period choices and scale-independent geometry off the GTK thread."""
    options, span = paid_rate_period_options(history)
    available, _ = select_paid_rate_period(history, None)
    periods = {}
    labels = {}
    for months, _label in options:
        points, coverage = select_paid_rate_period(available or history, months)
        values = [value for _day, value in points if value is not None]
        low = min(values, default=0)
        high = max(values, default=0)
        padding = max(1, (high - low) * 0.15)
        low, high = low - padding, high + padding
        segments, segment = [], []
        descriptions = []
        for index, (day, value) in enumerate(points):
            if day not in labels:
                text = f"30 days to {date.fromisoformat(day):%d %b %Y}"
                if value is None:
                    text += " · Incomplete coverage"
                labels[day] = (format_unit_price_pence(value) if value is not None else "—", text)
            descriptions.append(labels[day])
            if value is None:
                if segment:
                    segments.append(segment)
                    segment = []
            else:
                segment.append((index / max(1, len(points) - 1), (high - value) / (high - low)))
        if segment:
            segments.append(segment)
        periods[months] = {
            "points": points,
            "coverage": coverage,
            "bounds": (low, high),
            "segments": segments,
            "descriptions": descriptions,
            "edge_labels": [f"{date.fromisoformat(day):%d %b %Y}" for day, _ in points[::max(1, len(points) - 1)]],
        }
    return {"options": options, "span": span, "periods": periods}


def paid_rate_period_options(history):
    """Offer only fully spanned, distinct views, followed by all available data."""
    valid = [(day, value) for day, value in history if value is not None]
    if not valid:
        return [(None, "All available")], ""
    first, last = date.fromisoformat(valid[0][0]), date.fromisoformat(valid[-1][0])
    days = (last - first).days + 1
    following = last + timedelta(days=1)
    months = (following.year - first.year) * 12 + following.month - first.month
    months -= following.day < first.day
    span = f"{days} day{'s' if days != 1 else ''}" if months < 6 else f"{months} months"
    options = []
    seen = set()
    for duration, label in ((6, "6 months"), (12, "12 months"), (24, "24 months")):
        year, month = divmod(last.year * 12 + last.month - 1 - duration, 12)
        cutoff = date(year, month + 1, min(last.day, calendar.monthrange(year, month + 1)[1]))
        starts = [day for day, _ in valid if day > cutoff.isoformat()]
        if first <= cutoff and starts and starts[0] != valid[0][0] and starts[0] not in seen:
            options.append((duration, label))
            seen.add(starts[0])
    options.append((None, f"All · {span}"))
    return options, f"Available history · {span}"


def select_paid_rate_period(history, months):
    """Trim unavailable edges while retaining calendar gaps inside the period."""
    if not history:
        return [], "Refresh usage history to load matched prices."
    if months is None:
        valid = [index for index, (_day, value) in enumerate(history) if value is not None]
        if not valid:
            return [], "Each point needs 30 days of matched usage and prices."
        points = history[valid[0]:valid[-1] + 1]
        return points, "Gaps mark missing usage or prices." if any(value is None for _, value in points) else ""
    end = date.fromisoformat(history[-1][0])
    year, month = divmod(end.year * 12 + end.month - 1 - months, 12)
    start = date(year, month + 1, min(end.day, calendar.monthrange(year, month + 1)[1]))
    requested = [point for point in history if start.isoformat() < point[0] <= end.isoformat()]
    valid = [index for index, (_day, value) in enumerate(requested) if value is not None]
    if not valid:
        return [], "No complete 30-day averages in this period. Each point needs 30 days of matched usage and prices."
    points = requested[valid[0]:valid[-1] + 1]
    messages = []
    if len(valid) < (end - start).days:
        first, last = (date.fromisoformat(points[index][0]) for index in (0, -1))
        messages.append(f"Available {first:%d %b %Y}–{last:%d %b %Y}; the full selected period isn’t available yet.")
    if any(value is None for _day, value in points):
        messages.append("Gaps mark missing usage or prices.")
    return points, " ".join(messages)


def build_paid_rate_history(daily_costs, synced_at):
    """Daily trailing 30-day energy rates; None explicitly marks incomplete windows."""
    end = latest_complete_local_day(synced_at)
    if end is None:
        return []
    by_date = strongest_days(daily_costs)
    points = []
    if not by_date:
        return points
    window = deque()
    kwh = cost = 0.0
    missing = positive = 0
    span = min(5 * 366 + 29, (end - date.fromisoformat(min(by_date))).days)
    for offset in range(span, -1, -1):
        key = (end - timedelta(days=offset)).isoformat()
        record = by_date.get(key, {})
        valid = (is_complete_usage_day(key, record.get("sample_count", 0))
                 and record.get("missing_rate_count", 0) == 0
                 and record.get("energy_cost_gbp") is not None and record.get("matched_kwh") is not None)
        usage, amount = (float(record["matched_kwh"]), float(record["energy_cost_gbp"])) if valid else (0, 0)
        window.append((usage, amount, valid))
        kwh += usage
        cost += amount
        positive += usage > 0
        missing += not valid
        if len(window) > 30:
            old_usage, old_amount, old_valid = window.popleft()
            kwh -= old_usage
            cost -= old_amount
            positive -= old_usage > 0
            missing -= not old_valid
        if offset <= 5 * 366:
            rate = 100 * cost / kwh if len(window) == 30 and not missing and positive and kwh > 0 else None
            points.append((key, rate))
    return points


def build_trailing_paid_rate(daily_costs, synced_at):
    """Usage-weighted energy rate for the 30 GB dates before synchronization."""
    end = latest_complete_local_day(synced_at)
    if end is None:
        return _insight_empty("Refresh usage history to calculate the last 30 days.")
    start = end - timedelta(days=29)
    days = {}
    for day in daily_costs:
        day_text = day.get("date", "")
        if not isinstance(day_text, str) or not start.isoformat() <= day_text <= end.isoformat():
            continue
        if not is_complete_usage_day(day_text, day.get("sample_count", 0), synced_at):
            continue
        if day.get("missing_rate_count", 0) or "energy_cost_gbp" not in day:
            continue
        days[day_text] = day
    kwh = sum(float(day.get("matched_kwh", day.get("kwh", 0)) or 0) for day in days.values())
    cost = sum(float(day["energy_cost_gbp"] or 0) for day in days.values())
    period = f"{start:%d %b %Y}–{end:%d %b %Y}"
    coverage = f"{len(days)}/30 complete days with matched rates."
    detail = f"{period} · {coverage} Usage-weighted; excludes standing charges."
    if kwh <= 0:
        return _insight_empty(f"{detail} Needs non-zero matched usage.")
    if len(days) < 30:
        detail += " Incomplete days excluded."
    return {"text": format_unit_price_pence(cost / kwh * 100), "detail": detail}


def _build_usage_pattern_insights(parsed_samples, daily_costs=None):
    baseline = _build_always_on_baseline(parsed_samples)
    peak = _build_peak_usage_pattern(parsed_samples)
    rate_capture = _build_rate_capture(daily_costs or [])
    return {
        "baseline_text": baseline["text"],
        "baseline_detail": baseline["detail"],
        "peak_text": peak["text"],
        "peak_detail": peak["detail"],
        "cheap_rate_text": rate_capture["cheap_rate_text"],
        "cheap_rate_detail": rate_capture["cheap_rate_detail"],
        "average_unit_text": rate_capture["average_unit_text"],
        "average_unit_detail": rate_capture["average_unit_detail"],
    }


def _build_always_on_baseline(parsed_samples):
    daily_slots = _daily_complete_slots(parsed_samples)
    if len(daily_slots) < 7:
        return _insight_empty("Needs seven complete days of usage data.")

    daily_minimums = [
        min(slot["consumption"] for slot in slots)
        for _day, slots in daily_slots[-30:]
    ]
    if not daily_minimums:
        return _insight_empty("Needs complete half-hour usage data.")

    typical_half_hour_kwh = _median(daily_minimums)
    watts = round(typical_half_hour_kwh * 2 * 1000)
    daily_kwh = typical_half_hour_kwh * 48
    return {
        "text": f"~{watts} W",
        "detail": f"About {daily_kwh:.1f} kWh/day before active use.",
    }


def _build_peak_usage_pattern(parsed_samples):
    if not parsed_samples:
        return _insight_empty("Needs usage samples.")

    band_totals = {name: 0.0 for name, _start, _end in USAGE_BANDS}
    slot_totals = {}
    total_kwh = 0.0
    for sample in parsed_samples:
        local_start = sample["local_start"]
        consumption = sample["consumption"]
        total_kwh += consumption
        band_totals[_band_for_hour(local_start.hour)] += consumption
        slot_key = sample["slot_key"]
        slot_totals[slot_key] = slot_totals.get(slot_key, 0.0) + consumption

    if total_kwh <= 0:
        return _insight_empty("Needs non-zero usage samples.")

    peak_band, peak_band_kwh = max(band_totals.items(), key=lambda item: item[1])
    peak_share = (peak_band_kwh / total_kwh) * 100
    peak_slot, _slot_kwh = max(slot_totals.items(), key=lambda item: item[1])
    peak_slot_end = _format_half_hour_end(peak_slot)
    return {
        "text": f"{peak_band} ({peak_share:.0f}%)",
        "detail": f"Most-used half-hour is usually {peak_slot}-{peak_slot_end}.",
    }


def _build_rate_capture(daily_costs: list[dict]):
    complete_days = [
        day for day in daily_costs
        if is_complete_usage_day(day.get("date"), day.get("sample_count", 0))
        and day.get("missing_rate_count", 0) == 0
    ]
    matched_kwh = sum(float(day.get("matched_kwh", day.get("kwh", 0.0)) or 0.0) for day in complete_days)
    if matched_kwh <= 0:
        empty = _insight_empty("Needs matched historical rates.")
        return {
            "cheap_rate_text": empty["text"],
            "cheap_rate_detail": empty["detail"],
            "average_unit_text": empty["text"],
            "average_unit_detail": empty["detail"],
        }

    has_price_band_data = all(
        day.get("price_band_version") == PRICE_BAND_VERSION
        and "matched_kwh" in day
        and "cheap_kwh" in day
        and "high_kwh" in day
        and "negative_kwh" in day
        for day in complete_days
    )
    cheap_kwh = sum(float(day.get("cheap_kwh", 0.0) or 0.0) for day in complete_days)
    negative_kwh = sum(float(day.get("negative_kwh", 0.0) or 0.0) for day in complete_days)
    high_kwh = sum(float(day.get("high_kwh", 0.0) or 0.0) for day in complete_days)
    energy_cost = sum(float(day.get("energy_cost_gbp", 0.0) or 0.0) for day in complete_days)

    average_unit_pence = (energy_cost / matched_kwh) * 100
    if not has_price_band_data:
        return {
            "cheap_rate_text": "—",
            "cheap_rate_detail": "Refresh usage history to classify cheap-rate usage.",
            "average_unit_text": format_unit_price_pence(average_unit_pence),
            "average_unit_detail": "Effective energy rate across matched days.",
        }

    cheap_share = (cheap_kwh / matched_kwh) * 100
    high_share = (high_kwh / matched_kwh) * 100
    negative_detail = (
        f" {negative_kwh:.1f} kWh was at negative prices."
        if negative_kwh > 0.05
        else ""
    )
    return {
        "cheap_rate_text": f"{cheap_share:.0f}%",
        "cheap_rate_detail": (
            f"{cheap_kwh:.1f} of {matched_kwh:.1f} kWh below "
            f"{format_price_threshold(LOW_PRICE_THRESHOLD_GBP)}."
            f"{negative_detail}"
        ),
        "average_unit_text": format_unit_price_pence(average_unit_pence),
        "average_unit_detail": (
            f"{high_share:.0f}% of usage was at "
            f"{format_price_threshold(HIGH_PRICE_THRESHOLD_GBP)} or above."
        ),
    }


def _daily_complete_slots(parsed_samples):
    slots_by_day = {}
    for sample in parsed_samples:
        slots_by_day.setdefault(sample["day_key"], []).append(sample)

    complete = [
        (day_key, slots)
        for day_key, slots in sorted(slots_by_day.items())
        if is_complete_usage_day(day_key, len(slots))
    ]
    return complete


def _parse_samples(samples: list[dict]):
    parsed_by_start = {}
    for sample in samples:
        interval_start = sample.get("interval_start")
        consumption = sample.get("consumption")
        if interval_start is None or consumption is None:
            continue
        try:
            start = sample_start_utc(sample)
            if not start:
                continue
            consumption = float(consumption)
            if not isfinite(consumption):
                continue
            local_start = start.astimezone(UK_TIMEZONE)
            parsed_by_start[start.astimezone(UTC)] = {
                "start": start,
                "local_start": local_start,
                "day_key": local_start.date().isoformat(),
                "slot_key": f"{local_start.hour:02d}:{local_start.minute:02d}",
                "consumption": consumption,
            }
        except (TypeError, ValueError):
            continue
    return [parsed_by_start[start] for start in sorted(parsed_by_start)]


def _expected_samples_for_day_text(day_text):
    try:
        day = datetime.fromisoformat(day_text).date()
    except (TypeError, ValueError):
        return 48
    return expected_half_hours_for_local_day(day)


def _band_for_hour(hour: int):
    for name, start, end in USAGE_BANDS:
        if start <= hour < end:
            return name
    return USAGE_BANDS[-1][0]


def _format_half_hour_end(start_text: str):
    start = datetime.strptime(start_text, "%H:%M").replace(tzinfo=UTC)
    return (start + timedelta(minutes=30)).strftime("%H:%M")


def _median(values):
    sorted_values = sorted(values)
    midpoint = len(sorted_values) // 2
    if len(sorted_values) % 2:
        return sorted_values[midpoint]
    return (sorted_values[midpoint - 1] + sorted_values[midpoint]) / 2


def _insight_empty(detail: str):
    return {"text": "—", "detail": detail}


def _get_complete_days(sorted_days, daily_sample_counts, synced_at):
    if not sorted_days:
        return []

    complete_days = []
    for day_key, value in sorted_days:
        if is_complete_usage_day(
            day_key,
            daily_sample_counts.get(day_key, 0),
            synced_at,
        ):
            complete_days.append((day_key, value))

    return complete_days


def _get_seven_day_trend_pct(complete_values):
    if len(complete_values) < 14:
        return None

    recent_7 = complete_values[-7:]
    previous_7 = complete_values[-14:-7]
    recent_avg = sum(recent_7) / len(recent_7)
    previous_avg = sum(previous_7) / len(previous_7)
    if previous_avg <= 0:
        return None

    return ((recent_avg - previous_avg) / previous_avg) * 100.0
