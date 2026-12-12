try:
    from .price_formatting import format_unit_price_gbp
    from .time_formatting import format_time_from_now, format_uk_time_window
    from .uk_time import UK_TIMEZONE
except ImportError:
    from price_formatting import format_unit_price_gbp
    from time_formatting import format_time_from_now, format_uk_time_window
    from uk_time import UK_TIMEZONE

MISSING_TIMER_DETAIL = "Not enough price data"
MISSING_TIMER_TEXT = "—"


def build_find_cheapest_presentation(
    cheapest_slot,
    start_timer_slot,
    finish_timer_slot,
    duration_hours,
    now,
):
    if not cheapest_slot:
        return None

    best_start = cheapest_slot['start']
    best_end = cheapest_slot['end']
    best_average_price = cheapest_slot['average_price_gbp']
    start_day = best_start.astimezone(UK_TIMEZONE).date()
    end_day = best_end.astimezone(UK_TIMEZONE).date()
    dates = f"{start_day:%a %d %b}"
    if end_day != start_day:
        dates += f" – {end_day:%a %d %b}"
    window = format_uk_time_window(best_start, best_end)

    return {
        "highlight_start": best_start,
        "highlight_end": best_end,
        "highlight_label": f"Best {format_duration(duration_hours)}",
        "best_window_text": f"Now · {window}" if best_start == now else window,
        "best_window_dates": dates,
        "average_price_text": format_unit_price_gbp(best_average_price),
        "start_timer_text": _format_timer_relative_start(start_timer_slot, now),
        "finish_timer_text": _format_timer_relative_finish(finish_timer_slot, now),
        "start_timer_detail": format_timer_slot_detail(start_timer_slot, best_average_price, now),
        "finish_timer_detail": format_timer_slot_detail(finish_timer_slot, best_average_price, now),
    }


def build_fixed_start_presentation(slot, best_average_price, now=None):
    if not slot:
        return None

    return {
        "highlight_start": slot['start'],
        "highlight_end": slot['end'],
        "window_text": format_time_window(slot['start'], slot['end'], now),
        "average_price_text": format_unit_price_gbp(slot['average_price_gbp']),
        "comparison_text": format_price_comparison(
            slot['average_price_gbp'],
            best_average_price,
        ),
    }


def format_time_window(start_time, end_time, now=None):
    text = format_uk_time_window(start_time, end_time)
    if now is None:
        return text
    start_day = start_time.astimezone(UK_TIMEZONE).date()
    end_day = end_time.astimezone(UK_TIMEZONE).date()
    if end_day != start_day:
        text += f" ({end_day:%a %d %b} finish)"
    if start_day != now.astimezone(UK_TIMEZONE).date():
        return f"{start_day:%a %d %b} · {text}"
    return text


def format_duration(duration_hours):
    hours = int(duration_hours)
    minutes = round((duration_hours - hours) * 60)
    if minutes == 0:
        return f"{hours}h"
    if not hours:
        return f"{minutes}m"
    return f"{hours}h {minutes}m"


def format_timer_slot_detail(slot, best_average_price, now=None):
    if not slot:
        return MISSING_TIMER_DETAIL

    detail = f"{format_time_window(slot['start'], slot['end'], now)} · {format_unit_price_gbp(slot['average_price_gbp'])}"
    price_delta = format_price_delta(slot['average_price_gbp'], best_average_price)
    if price_delta:
        detail = f"{detail} · {price_delta}"
    return detail


def _price_delta_pence(average_price, best_average_price):
    # Compare the displayed rates so equal prices never have a visible surcharge.
    return round((round(average_price, 4) - round(best_average_price, 4)) * 100, 2)


def format_price_delta(average_price, best_average_price):
    delta = _price_delta_pence(average_price, best_average_price)
    return f"{delta:+g}p/kWh" if delta else None


def format_price_comparison(average_price, best_average_price):
    delta = _price_delta_pence(average_price, best_average_price)
    if not delta:
        return "Same as cheapest"

    comparison = "more" if delta > 0 else "less"
    return f"{abs(delta):g}p/kWh {comparison}"


def _format_timer_relative_start(slot, now):
    if not slot:
        return MISSING_TIMER_TEXT
    return format_time_from_now(slot['start'], now)


def _format_timer_relative_finish(slot, now):
    if not slot:
        return MISSING_TIMER_TEXT
    return format_time_from_now(slot['end'], now)
