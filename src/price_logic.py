import re
from bisect import bisect_right
from datetime import UTC, datetime, time, timedelta
from math import isclose, isfinite


def extract_product_code(selected_tariff_code):
    parts = selected_tariff_code.split('-')
    return '-'.join(parts[2:-1])


def ordered_prices(prices):
    if isinstance(prices, _OrderedPrices):
        return prices
    return _OrderedPrices(sorted(prices, key=lambda price: price["valid_from"]))


class _OrderedPrices(tuple):
    """An immutable sorted snapshot shared by all comparisons in one Plan calculation."""


def find_cheapest_slot(
    prices,
    now,
    duration_hours,
    start_within_hours,
    whole_hour_starts_only=False,
):
    now = now.astimezone(UTC)
    duration = timedelta(hours=duration_hours)
    latest = now + timedelta(hours=start_within_hours) - duration
    ordered = ordered_prices(prices)
    # Compare an immediate run with future tariff boundaries. The first
    # and last partial intervals are charged for their actual elapsed time.
    starts = [now, *(p["valid_from"] for p in ordered if now < p["valid_from"] <= latest)]
    # For half-hour multiples the cost varies linearly between boundaries.
    # The final partial segment may reach its minimum at the deadline.
    if latest > starts[-1]:
        starts.append(latest)
    best = None
    for start in starts:
        if start > latest:
            break
        if whole_hour_starts_only and (start.minute or start.second or start.microsecond):
            continue
        average = _calculate_weighted_average_price(ordered, start, start + duration)
        if average is None:
            continue
        if best is None or (average < best["average_price_gbp"] and not isclose(
            average, best["average_price_gbp"], abs_tol=1e-12, rel_tol=0
        )):
            best = {"start": start, "end": start + duration, "average_price_gbp": average}
    return best


def find_cheapest_timer_slot(prices, now, duration_hours, start_within_hours, timer_mode):
    now = now.astimezone(UTC)
    duration = timedelta(hours=duration_hours)
    cutoff = now + timedelta(hours=start_within_hours)
    sorted_prices = ordered_prices(prices)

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

        if average_price < best_average_price and not isclose(average_price, best_average_price, abs_tol=1e-12, rel_tol=0):
            best_average_price = average_price
            best_slot = {
                'start': start,
                'end': end,
                'average_price_gbp': average_price,
            }

    return best_slot


def build_fixed_start_price_window(prices, start, duration_hours):
    end = start + timedelta(hours=duration_hours)
    sorted_prices = ordered_prices(prices)
    average_price = _calculate_weighted_average_price(sorted_prices, start, end)
    if average_price is None:
        return None

    return {
        'start': start,
        'end': end,
        'average_price_gbp': average_price,
    }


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
):
    """
    Expands day/night unit-rate records into the half-hour windows used by the chart.
    The Economy 7 switching times are treated as UTC clock times.
    Historical costing requires a dated rate covering each entire half-hour.
    """
    current = _floor_to_half_hour(period_start.astimezone(UTC))
    period_end = period_end.astimezone(UTC)
    day_lookup = _dated_register_lookup(day_rates)
    night_lookup = _dated_register_lookup(night_rates)
    prices = []

    while current < period_end:
        next_slot = current + timedelta(minutes=30)
        night = _is_night_slot(current, night_start, night_end)
        starts, ranges = night_lookup if night else day_lookup
        index = bisect_right(starts, current) - 1
        rate = ranges[index][2] if index >= 0 and next_slot <= ranges[index][1] else None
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


def unambiguous_rates(records):
    """An API can return parallel payment variants. Never use response order to price a conflict."""
    by_start = {}
    for rate in records:
        parsed = _parse_rate_window(rate)
        if not parsed or parsed[0] >= parsed[1]:
            continue
        try:
            value = float(rate["value_inc_vat"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if not isfinite(value):
            continue
        start, end = parsed
        if start in by_start:
            prior = by_start[start]
            if (prior is None or not isclose(float(prior["value_inc_vat"]), value, rel_tol=0, abs_tol=1e-12)
                    or _parse_rate_window(prior)[1] != end):
                by_start[start] = None
                continue
        by_start[start] = rate
    # A later record supersedes an open-ended predecessor, even when
    # conflicting variants make the later price unknown.
    ordered = sorted(by_start.items())
    result = []
    for index, (_start, rate) in enumerate(ordered):
        if rate is None:
            continue
        if index + 1 < len(ordered):
            next_start = ordered[index + 1][0]
            if _parse_rate_window(rate)[1] > next_start:
                rate = {**rate, "valid_to": next_start.isoformat()}
        result.append(rate)
    return result


def current_rate_record(records, now):
    starts, ranges = _dated_register_lookup(records)
    index = bisect_right(starts, now) - 1
    return ranges[index][2] if index >= 0 and now < ranges[index][1] else None


def normalize_forecast(records, period=None):
    result = []
    for rate in unambiguous_rates(records):
        start, end = _parse_rate_window(rate)
        if start != _floor_to_half_hour(start) or (rate.get("valid_to") is not None and end != _floor_to_half_hour(end)):
            continue
        step = timedelta(minutes=30)
        if period:
            start, end = max(start, period[0]), min(end, period[1])
        elif end - start != step:
            continue
        while end - start >= step:
            result.append({"valid_from": start.isoformat(), "valid_to": (start + step).isoformat(),
                           "value_inc_vat": float(rate["value_inc_vat"])})
            start += step
    return result


def _dated_register_lookup(rates):
    ranges = []
    for rate in unambiguous_rates(rates):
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
            if rate.get('valid_to') is not None
            else datetime.max.replace(tzinfo=UTC)
        )
        if valid_from.tzinfo is None or valid_to.tzinfo is None:
            return None
        return valid_from.astimezone(UTC), valid_to.astimezone(UTC)
    except (KeyError, ValueError, TypeError, OverflowError):
        return None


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
            alternatives = {method["code"] for method in tariff_types.values()
                            if isinstance(method, dict) and method.get("code")}
            if len(alternatives) == 1:
                tariff_code = alternatives.pop()

        if tariff_code:
            region_name = region_code_to_name[region_code]
            region_to_tariffs_map[region_code].append({
                'code': tariff_code,
                'full_name': f"{product_name} ({region_name})",
            })

    return region_to_tariffs_map


def infer_tariff_type_from_code(tariff_code):
    code = tariff_code.upper().replace("_", "-")
    tokens = set(re.findall(r"[A-Z0-9]+", code))
    if tokens & {"OUTGOING", "EXPORT", "FLUX", "COSY", "DRIVE"}:
        return None
    if code.startswith("E-2R-"):
        return "DUAL"
    if tokens & {"INTELLI", "INTELLIGENT"}:
        return "INTELLIGENT" if "GO" in tokens or "INTELLI" in tokens else None
    if "GO" in tokens:
        return "GO"
    return "AGILE" if "AGILE" in tokens else None


def active_product(products, tariff_type, now):
    candidates = []
    for product in products:
        if not isinstance(product, dict) or not isinstance(product.get("code"), str):
            continue
        code = product["code"]
        name = str(product.get("full_name", ""))
        tokens = set(re.findall(r"[A-Z0-9]+", name.upper()))
        if product.get("is_export") or tokens & {"OUTGOING", "EXPORT", "FLUX", "COSY", "DRIVE"}:
            continue
        if infer_tariff_type_from_code(code) != tariff_type:
            continue
        period = _parse_rate_window({"valid_from": product.get("available_from"), "valid_to": product.get("available_to")})
        if period and period[0] <= now < period[1]:
            candidates.append((period[0], code, product))
    if not candidates:
        return None
    newest = max(row[0] for row in candidates)
    matches = {code: product for start, code, product in candidates if start == newest}
    return next(iter(matches.values())) if len(matches) == 1 else None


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
