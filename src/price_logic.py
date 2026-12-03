from bisect import bisect_right
from datetime import UTC, datetime, time, timedelta
from itertools import pairwise

try:
    from .uk_time import UK_TIMEZONE
except ImportError:
    from uk_time import UK_TIMEZONE


def extract_product_code(selected_tariff_code):
    parts = selected_tariff_code.split('-')
    return '-'.join(parts[2:-1])


def find_cheapest_slot(
    prices,
    now,
    duration_hours,
    start_within_hours,
    whole_hour_starts_only=False,
):
    num_slots = round(duration_hours * 2)
    cutoff = now + timedelta(hours=start_within_hours)
    sorted_prices = sorted(prices, key=lambda price: price['valid_from'])
    prices_to_search = [p for p in sorted_prices if now < p['valid_to'] and p['valid_from'] < cutoff]

    if len(prices_to_search) < num_slots:
        return None

    best_window = None
    best_total_price = float('inf')

    for i in range(len(prices_to_search) - num_slots + 1):
        window = prices_to_search[i:i + num_slots]
        if whole_hour_starts_only and window[0]['valid_from'].astimezone(UK_TIMEZONE).minute != 0:
            continue
        if window[-1]['valid_to'] > cutoff or not _has_contiguous_price_coverage(window):
            continue

        total_price = sum(p['price_gbp'] for p in window)
        if total_price < best_total_price:
            best_total_price = total_price
            best_window = window

    if not best_window:
        return None

    return {
        'start': best_window[0]['valid_from'],
        'end': best_window[-1]['valid_to'],
        'average_price_gbp': best_total_price / num_slots,
    }


def find_cheapest_timer_slot(prices, now, duration_hours, start_within_hours, timer_mode):
    now = now.replace(second=0, microsecond=0)
    duration = timedelta(hours=duration_hours)
    cutoff = now + timedelta(hours=start_within_hours)
    sorted_prices = sorted(prices, key=lambda price: price['valid_from'])

    best_slot = None
    best_average_price = float('inf')

    for hours_from_now in range(start_within_hours + 1):
        timer_time = now + timedelta(hours=hours_from_now)
        if timer_mode == "start":
            start = timer_time
            end = start + duration
        elif timer_mode == "finish":
            end = timer_time
            start = end - duration
        else:
            raise ValueError(f"Unsupported timer mode: {timer_mode}")

        if start < now or end > cutoff:
            continue

        average_price = _calculate_weighted_average_price(sorted_prices, start, end)
        if average_price is None:
            continue

        if average_price < best_average_price:
            best_average_price = average_price
            best_slot = {
                'start': start,
                'end': end,
                'average_price_gbp': average_price,
            }

    return best_slot


def build_fixed_start_price_window(prices, start, duration_hours):
    end = start + timedelta(hours=duration_hours)
    sorted_prices = sorted(prices, key=lambda price: price['valid_from'])
    average_price = _calculate_weighted_average_price(sorted_prices, start, end)
    if average_price is None:
        return None

    return {
        'start': start,
        'end': end,
        'average_price_gbp': average_price,
    }


def _has_contiguous_price_coverage(window):
    return all(
        current_price['valid_to'] == next_price['valid_from']
        for current_price, next_price in pairwise(window)
    )


def _calculate_weighted_average_price(prices, start, end):
    duration_seconds = (end - start).total_seconds()
    if duration_seconds <= 0:
        return None

    cursor = start
    total_price_seconds = 0.0

    for price in prices:
        if price['valid_to'] <= cursor:
            continue
        if price['valid_from'] >= end:
            break
        if price['valid_from'] > cursor:
            return None

        overlap_start = max(cursor, price['valid_from'])
        overlap_end = min(end, price['valid_to'])
        if overlap_end <= overlap_start:
            continue

        total_price_seconds += price['price_gbp'] * (overlap_end - overlap_start).total_seconds()
        cursor = overlap_end
        if cursor >= end:
            return total_price_seconds / duration_seconds

    return None


def build_dual_register_price_windows(
    day_rates,
    night_rates,
    period_start,
    period_end,
    # Octopus documents smart-meter Economy 7 off-peak as 00:30-07:30 UTC.
    # https://octopus.energy/help-and-faqs/articles/what-is-an-economy-7-meter-and-tariff/
    night_start=time(0, 30),
    night_end=time(7, 30),
    *,
    respect_validity=False,
):
    """
    Expands day/night unit-rate records into the half-hour windows used by the chart.
    The Economy 7 switching times are treated as UTC clock times.
    Historical costing requires a dated rate covering each entire half-hour.
    """
    current = _floor_to_half_hour(period_start.astimezone(UTC))
    period_end = period_end.astimezone(UTC)
    if respect_validity:
        day_lookup = _dated_register_lookup(day_rates)
        night_lookup = _dated_register_lookup(night_rates)
    else:
        day_rate = _representative_register_rate(day_rates, current, period_end)
        night_rate = _representative_register_rate(night_rates, current, period_end)
    prices = []

    while current < period_end:
        next_slot = current + timedelta(minutes=30)
        night = _is_night_slot(current, night_start, night_end)
        if respect_validity:
            starts, ranges = night_lookup if night else day_lookup
            index = bisect_right(starts, current) - 1
            rate = ranges[index][2] if index >= 0 and next_slot <= ranges[index][1] else None
        else:
            rate = night_rate if night else day_rate
        if rate:
            prices.append({
                'valid_from': current.isoformat().replace("+00:00", "Z"),
                'valid_to': next_slot.isoformat().replace("+00:00", "Z"),
                'value_inc_vat': rate['value_inc_vat'],
            })
        current = next_slot

    return prices


def _floor_to_half_hour(value):
    minute = 0 if value.minute < 30 else 30
    return value.replace(minute=minute, second=0, microsecond=0)


def _is_night_slot(value, night_start, night_end):
    slot_time = value.time().replace(tzinfo=None)
    if night_start <= night_end:
        return night_start <= slot_time < night_end
    return slot_time >= night_start or slot_time < night_end


def _representative_register_rate(rates, period_start, period_end):
    parsed_rates = []
    for rate in rates:
        parsed = _parse_rate_window(rate)
        if not parsed:
            continue

        valid_from, valid_to = parsed
        if valid_from < period_end and period_start < valid_to:
            parsed_rates.append((rate, valid_from, valid_to))

    if not parsed_rates:
        return None

    current_rate = next(
        (rate for rate, valid_from, valid_to in parsed_rates if valid_from <= period_start < valid_to),
        None,
    )
    if current_rate:
        return current_rate

    return min(parsed_rates, key=lambda item: item[1])[0]


def _dated_register_lookup(rates):
    ranges = []
    for rate in rates:
        parsed = _parse_rate_window(rate)
        if parsed and parsed[0] < parsed[1] and "value_inc_vat" in rate:
            ranges.append((*parsed, rate))
    ranges.sort(key=lambda item: item[0])
    return [start for start, _, _ in ranges], ranges


def _parse_rate_window(rate):
    try:
        valid_from = datetime.fromisoformat(rate['valid_from'])
        valid_to = (
            datetime.fromisoformat(rate['valid_to'])
            if rate.get('valid_to')
            else datetime.max.replace(tzinfo=UTC)
        )
    except (KeyError, ValueError, TypeError):
        return None

    if valid_from.tzinfo is None or valid_to.tzinfo is None:
        return None
    return valid_from, valid_to


def build_region_to_tariffs_map(product_data, region_code_to_name):
    region_to_tariffs_map = {code: [] for code in region_code_to_name}
    product_name = product_data.get('full_name', 'Agile Tariff')
    tariffs = product_data.get('single_register_electricity_tariffs', {})

    for region_code, tariff_types in tariffs.items():
        if region_code not in region_code_to_name:
            continue

        tariff_code = None
        if 'direct_debit_monthly' in tariff_types and 'code' in tariff_types['direct_debit_monthly']:
            tariff_code = tariff_types['direct_debit_monthly']['code']
        else:
            for payment_method in tariff_types.values():
                if isinstance(payment_method, dict) and 'code' in payment_method:
                    tariff_code = payment_method['code']
                    break

        if tariff_code:
            region_name = region_code_to_name[region_code]
            region_to_tariffs_map[region_code].append({
                'code': tariff_code,
                'full_name': f"{product_name} ({region_name})",
            })

    return region_to_tariffs_map


def infer_tariff_type_from_code(tariff_code):
    normalized = tariff_code.upper().replace("_", "-")
    if "INTELLI" in normalized:
        return "INTELLIGENT"
    if "GO" in normalized.split("-"):
        return "GO"
    return "AGILE"


def get_tariff_options(catalogue, region_code, tariff_type, saved_code):
    """Include a compatible saved tariff even when it is absent from the catalogue."""
    tariffs = catalogue.get(region_code, [])
    for index, tariff in enumerate(tariffs):
        if tariff["code"] == saved_code:
            return tariffs, index

    if (
        region_code
        and saved_code.startswith(("E-1R-", "E-2R-"))
        and extract_product_code(saved_code)
        and saved_code.endswith(f"-{region_code.removeprefix('_')}")
        and infer_tariff_type_from_code(saved_code) == tariff_type
    ):
        return [*tariffs, {"code": saved_code, "full_name": f"Saved tariff ({saved_code})"}], len(tariffs)
    return tariffs, 0
