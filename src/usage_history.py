import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from math import isfinite
from urllib.parse import quote, urlencode

import requests

from .historical_costs import build_daily_costs, build_tariff_periods, get_usage_period, parse_octopus_datetime
from .octopus_api import OctopusApiError, get_json, page_session
from .price_bands import PRICE_BAND_VERSION
from .price_logic import build_dual_register_price_windows, extract_product_code
from .uk_time import UK_TIMEZONE, is_complete_usage_day
from .uk_time import sample_start_utc as _parse_sample_start
from .usage_seasonality import (
    USAGE_ARCHIVE_DAYS,
    build_daily_usage_archive,
    merge_daily_usage_archive,
    should_replace_daily_usage,
    strongest_days,
)

USAGE_HISTORY_DAYS = 120
USAGE_REFRESH_OVERLAP_DAYS = 7
USAGE_CACHE_VERSION = 4
ACCOUNT_NUMBER_PATTERN = re.compile(r"A-[A-Z0-9]+", re.IGNORECASE)


def get_account_data(account_number, *, api_key=None):
    account_number = account_number.strip()
    if not account_number:
        raise OctopusApiError("Missing account number.")
    if not ACCOUNT_NUMBER_PATTERN.fullmatch(account_number):
        raise OctopusApiError("The account number format is invalid.")

    return get_json(
        f"https://api.octopus.energy/v1/accounts/{quote(account_number, safe='')}/",
        use_api_key=True,
        api_key=api_key,
        timeout=10,
    )


def fetch_recent_usage_samples(account_data, period_from=None, now=None):
    now = now or datetime.now(UTC)
    if period_from is None:
        period_from = now - timedelta(days=USAGE_HISTORY_DAYS)
    return _fetch_usage_samples(account_data, period_from, now)


def fetch_daily_usage_archive(account_data, period_from=None, now=None, *, meter_identity=None, failures=None):
    now = now or datetime.now(UTC)
    if period_from is None:
        period_from = now - timedelta(days=USAGE_ARCHIVE_DAYS)
    reading_batch = _fetch_usage_samples(account_data, period_from, now, meter_identity=meter_identity)
    costs = build_historical_usage_costs(account_data, reading_batch.samples, mpan=reading_batch.mpan, failures=failures)
    return _build_daily_archive(reading_batch.samples, costs)


def _build_daily_archive(samples, daily_costs):
    costs = {day["date"]: day for day in daily_costs}
    return [{**day, **costs.get(day["date"], {})} for day in build_daily_usage_archive(samples)]


@dataclass
class MeterSamples:
    samples: list[dict]
    meter_identity: str | None = None
    mpan: str | None = None


class MeterConsumptionUnavailable(OctopusApiError):
    """The first consumption request for a meter returned HTTP 410."""


def refresh_recent_usage_samples(account_data, cached_data, now):
    """Refetch the full recent window when the selected meter changes."""
    cached_data = _compatible_usage_cache(cached_data)
    refresh_start = get_usage_refresh_start(cached_data, now)
    batch = fetch_recent_usage_samples(account_data, period_from=refresh_start, now=now)
    if not cached_data or not batch.samples:
        return cached_data, batch

    cached_meter = cached_data.get("meter_identity")
    if cached_meter == batch.meter_identity:
        return cached_data, batch

    if cached_meter is None:
        meter_points = [
            meter_point
            for property_data in account_data.get("properties", [])
            for meter_point in property_data.get("electricity_meter_points", [])
        ]
        if len(meter_points) == 1 and len(meter_points[0].get("meters", [])) == 1:
            # Old caches can be associated safely when there is only one source.
            return {**cached_data, "meter_identity": batch.meter_identity}, batch

    if refresh_start != get_usage_refresh_start(None, now):
        batch = _fetch_usage_samples(
            account_data, get_usage_refresh_start(None, now), now, meter_identity=batch.meter_identity,
        )
    return None, batch


def _meter_identity(mpan, serial_number):
    return sha256(f"{mpan}\0{serial_number}".encode()).hexdigest()


def _fetch_usage_samples(account_data, period_from, now, *, meter_identity=None):
    period_from_text = _format_octopus_datetime(period_from)
    period_to_text = _format_octopus_datetime(now)

    found_meter = False
    unavailable = None
    for property_data in account_data.get("properties", []):
        for meter_point in property_data.get("electricity_meter_points", []):
            if meter_identity is None and not _has_active_agreement(meter_point, now):
                continue

            mpan = meter_point.get("mpan")
            best_batch = MeterSamples([])
            for meter in meter_point.get("meters", []):
                serial_number = meter.get("serial_number")
                if not mpan or not serial_number:
                    continue

                identity = _meter_identity(mpan, serial_number)
                if meter_identity is not None and identity != meter_identity:
                    continue

                found_meter = True
                query = {
                    "period_from": period_from_text,
                    "period_to": period_to_text,
                    "order_by": "period",
                    "page_size": 1500,
                }

                url = (
                    f"https://api.octopus.energy/v1/electricity-meter-points/{quote(str(mpan), safe='')}"
                    f"/meters/{quote(str(serial_number), safe='')}/consumption/?"
                    + urlencode(query)
                )

                try:
                    samples = fetch_all_consumption_pages(url)
                except MeterConsumptionUnavailable as exc:
                    if meter_identity is not None:
                        raise
                    unavailable = exc
                    continue

                if len(samples) > len(best_batch.samples):
                    best_batch = MeterSamples(samples, identity, str(mpan))

            if best_batch.samples:
                return best_batch

    if meter_identity is not None and not found_meter:
        raise OctopusApiError("The selected electricity meter is no longer available.")
    if unavailable is not None:
        raise unavailable
    return MeterSamples([])


def get_usage_refresh_start(cached_data, now=None):
    """Return the bounded start time for a full or incremental usage refresh."""
    now = now or datetime.now(UTC)
    history_start = now - timedelta(days=USAGE_HISTORY_DAYS)
    cached_data = _compatible_usage_cache(cached_data)
    if not cached_data:
        return history_start

    cached_sample_starts = [
        sample_start
        for sample in cached_data.get("samples", [])
        if (sample_start := _parse_sample_start(sample)) is not None
    ]
    latest_sample_start = max(cached_sample_starts, default=None)
    if latest_sample_start is None:
        return history_start

    overlap_start_local = (
        min(latest_sample_start, now).astimezone(UK_TIMEZONE) - timedelta(days=USAGE_REFRESH_OVERLAP_DAYS)
    ).replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    overlap_start = overlap_start_local.astimezone(UTC)
    return max(history_start, overlap_start)


def get_usage_archive_refresh_start(cached_data, now=None):
    """Return a bounded start for a compact, local-day seasonal refresh."""
    now = now or datetime.now(UTC)
    archive_start = now - timedelta(days=USAGE_ARCHIVE_DAYS)
    cached_data = _compatible_usage_cache(cached_data)
    if not cached_data:
        return archive_start

    if not cached_data.get("cost_archive_backfilled"):
        return archive_start
    archive_dates = []
    for record in cached_data.get("daily_usage_archive", []):
        try:
            archive_dates.append(datetime.fromisoformat(record.get("date")).date())
        except (TypeError, ValueError):
            continue
    if not archive_dates:
        return archive_start

    overlap_day = max(archive_dates) - timedelta(days=USAGE_REFRESH_OVERLAP_DAYS)
    overlap_start = datetime.combine(overlap_day, datetime.min.time(), tzinfo=UK_TIMEZONE)
    return max(archive_start, overlap_start.astimezone(UTC))


def get_usage_repair_ranges(cached_data, now=None, force=False, older=False):
    """Select gaps within one 14-day calendar span, rotating checked gaps last."""
    now = now or datetime.now(UTC)
    cached_data = _compatible_usage_cache(cached_data)
    if not cached_data:
        return []
    last_check = parse_octopus_datetime(cached_data.get("repair_synced_at"))
    if not force and last_check and now - last_check < timedelta(days=7):
        return []
    today = now.astimezone(UK_TIMEZONE).date()
    cutoff = today - timedelta(days=USAGE_ARCHIVE_DAYS if older else USAGE_HISTORY_DAYS)
    records = strongest_days(cached_data["daily_usage_archive"], cached_data["daily_costs"])
    if not records:
        return []
    first_day = max(cutoff, datetime.fromisoformat(min(records)).date())
    recent_start = get_usage_refresh_start(cached_data, now).astimezone(UK_TIMEZONE).date()
    checked = cached_data.get("repair_checked_days", {})
    gaps = []
    day = first_day
    while day < recent_start:
        record = records.get(day.isoformat(), {})
        if (not is_complete_usage_day(day.isoformat(), record.get("sample_count", 0))
                or record.get("missing_rate_count", 0)
                or "energy_cost_gbp" not in record):
            gaps.append(day)
        day += timedelta(days=1)
    if not gaps:
        return []
    anchor = min(gaps, key=lambda day: (checked.get(day.isoformat(), ""), day))
    selected = [day for day in gaps if anchor <= day < anchor + timedelta(days=14)]
    ranges = []
    for day in selected:
        start = datetime.combine(day, datetime.min.time(), tzinfo=UK_TIMEZONE)
        end = start + timedelta(days=1)
        if ranges and ranges[-1][1] == start:
            ranges[-1] = (ranges[-1][0], end)
        else:
            ranges.append((start, end))
    return ranges


def repair_usage_history(account_data, cached_data, now=None, force=False, older=False):
    """Retry bounded gaps; preserve cached readings and costs on request failure."""
    now = now or datetime.now(UTC)
    ranges = get_usage_repair_ranges(cached_data, now, force, older)
    if not ranges:
        return cached_data
    readings, prices = [], []
    checked = dict(cached_data.get("repair_checked_days", {}))
    for start, end in ranges:
        batch = _fetch_usage_samples(
            account_data, start.astimezone(UTC), end.astimezone(UTC),
            meter_identity=cached_data.get("meter_identity"),
        )
        # The consumption API can return overlapping intervals: keep this range only.
        batch.samples = [
            sample for sample in batch.samples
            if (instant := _parse_sample_start(sample)) is not None and start <= instant < end
        ]
        batch.samples = samples_for_refresh(cached_data, batch.samples)
        costs = build_historical_usage_costs(account_data, batch.samples, mpan=batch.mpan)
        readings.extend(batch.samples)
        prices.extend(costs)
        day = start.date()
        while day < end.date():
            checked[day.isoformat()] = now.isoformat()
            day += timedelta(days=1)
    cutoff = (now.astimezone(UK_TIMEZONE).date() - timedelta(days=USAGE_ARCHIVE_DAYS)).isoformat()
    result = merge_usage_history(cached_data, readings, prices, now,
                                 fresh_daily_archive=_build_daily_archive(readings, prices))
    # A bounded repair cannot stand in for the five-year archive backfill.
    result["cost_archive_backfilled"] = bool(cached_data.get("cost_archive_backfilled"))
    result["repair_checked_days"] = {day: stamp for day, stamp in checked.items() if day >= cutoff}
    result["repair_synced_at"] = now.isoformat()
    return result


def recheck_dual_register_costs(account_data, previous, refreshed, mpan, now):
    """Rebuild costs saved before historical day/night rates used their dates."""
    if refreshed.get("dual_register_costs_rechecked"):
        return refreshed

    previous = previous or {}
    cached_days = {
        record["date"]
        for records in (previous.get("daily_usage_archive", []), previous.get("daily_costs", []))
        for record in records
        if "energy_cost_gbp" in record
    }
    if cached_days:
        day_starts = {
            day: datetime.fromisoformat(day).replace(tzinfo=UK_TIMEZONE)
            for day in cached_days
        }
        cutoff = now.astimezone(UK_TIMEZONE).date() - timedelta(days=USAGE_ARCHIVE_DAYS)
        day_starts = {day: start for day, start in day_starts.items() if start.date() >= cutoff}
        if day_starts:
            periods = build_tariff_periods(
                account_data, min(day_starts.values()), now, mpan=mpan,
            )
            affected = {
                day: start
                for day, start in day_starts.items()
                if any(
                    period["tariff_code"].startswith("E-2R-")
                    and period["valid_from"] < start + timedelta(days=1)
                    and start < period["valid_to"]
                    for period in periods
                )
            }
            if affected:
                return _replace_dual_register_costs(account_data, refreshed, mpan, now, affected)
    return {**refreshed, "dual_register_costs_rechecked": True}


def _replace_dual_register_costs(account_data, refreshed, mpan, now, affected):
    start = min(affected.values()).astimezone(UTC)
    end = min(now, (max(affected.values()) + timedelta(days=1)).astimezone(UTC))
    batch = _fetch_usage_samples(account_data, start, end, meter_identity=refreshed.get("meter_identity"))
    if not batch.samples:
        return refreshed
    failures = []
    costs_by_date = {
        day["date"]: day for day in build_historical_usage_costs(account_data, batch.samples, mpan=mpan, failures=failures)
    }
    if failures:
        raise OctopusApiError("Incomplete historical tariff recheck.")

    def corrected_cost(day):
        cost = costs_by_date.get(day["date"])
        if cost and cost["sample_count"] >= day.get("sample_count", 0):
            return cost
        return None

    archive = []
    for day in refreshed["daily_usage_archive"]:
        if day["date"] in affected:
            cost = corrected_cost(day)
            if cost:
                day = cost
            else:
                day = {key: day[key] for key in ("date", "kwh", "sample_count") if key in day}
        archive.append(day)
    daily_costs = []
    for day in refreshed["daily_costs"]:
        if day["date"] not in affected:
            daily_costs.append(day)
        elif cost := corrected_cost(day):
            daily_costs.append(cost)
    return {
        **refreshed,
        "daily_usage_archive": merge_daily_usage_archive([], archive, now),
        "daily_costs": daily_costs,
        "dual_register_costs_rechecked": True,
    }


def merge_usage_history(
    cached_data,
    fresh_samples,
    fresh_daily_costs,
    now=None,
    fresh_daily_archive=None,
    *,
    meter_identity=None,
):
    """Merge refreshed overlap data into a bounded, current usage cache payload."""
    now = now or datetime.now(UTC)
    history_start = now - timedelta(days=USAGE_HISTORY_DAYS)
    cached_data = _compatible_usage_cache(cached_data) or {}
    if meter_identity is not None and meter_identity != cached_data.get("meter_identity"):
        cached_data = {}

    changed_days = set()
    samples_by_start = {}
    for sample in cached_data.get("samples", []):
        sample_start = _parse_sample_start(sample)
        if sample_start is not None and sample_start >= history_start:
            samples_by_start[sample_start] = sample
    for sample in fresh_samples:
        sample_start = _parse_sample_start(sample)
        try:
            consumption = float(sample.get("consumption"))
        except (TypeError, ValueError):
            continue
        if sample_start is not None and sample_start >= history_start and isfinite(consumption):
            if samples_by_start.get(sample_start, {}).get("consumption") != consumption:
                changed_days.add(sample_start.astimezone(UK_TIMEZONE).date().isoformat())
            samples_by_start[sample_start] = sample

    merged_samples = [samples_by_start[sample_start] for sample_start in sorted(samples_by_start)]
    retained_dates = {
        sample_start.astimezone(UK_TIMEZONE).date().isoformat()
        for sample_start in samples_by_start
    }

    touched = [sample for start, sample in samples_by_start.items()
               if start.astimezone(UK_TIMEZONE).date().isoformat() in changed_days]
    totals = {day["date"]: day for day in build_daily_usage_archive(touched)}
    daily_costs_by_date = {
        day.get("date"): day
        for day in cached_data.get("daily_costs", [])
        if day.get("date") in retained_dates and day.get("date") not in changed_days
    }
    if fresh_daily_costs is not None:
        for day in fresh_daily_costs:
            day_key = day.get("date")
            if day_key in totals and day.get("sample_count", 0) < totals[day_key]["sample_count"]:
                continue
            if day_key in retained_dates and should_replace_daily_usage(daily_costs_by_date.get(day_key, {}), day):
                daily_costs_by_date[day_key] = day

    archive = [day for day in cached_data.get("daily_usage_archive", [])
               if day["date"] not in changed_days or day.get("sample_count", 0) > totals[day["date"]]["sample_count"]]
    incoming = [day for day in (fresh_daily_archive or []) if day["date"] not in totals
                or day.get("sample_count", 0) >= totals[day["date"]]["sample_count"]]
    incoming.extend(totals.values())
    incoming.extend(day for day in fresh_daily_costs or [] if day == daily_costs_by_date.get(day["date"]))

    return {
        "meter_identity": meter_identity or cached_data.get("meter_identity"),
        "archive_before": cached_data.get("archive_before"),
        "archive_retry_at": cached_data.get("archive_retry_at"),
        "repair_checked_days": cached_data.get("repair_checked_days", {}),
        "repair_synced_at": cached_data.get("repair_synced_at"),
        "samples": merged_samples,
        "daily_costs": [daily_costs_by_date[day] for day in sorted(daily_costs_by_date)],
        "daily_usage_archive": merge_daily_usage_archive(archive, incoming, now),
        "cost_archive_backfilled": bool(fresh_daily_archive is not None or cached_data.get("cost_archive_backfilled")),
        "dual_register_costs_rechecked": bool(cached_data.get("dual_register_costs_rechecked")),
        "cache_version": USAGE_CACHE_VERSION,
        "price_band_version": PRICE_BAND_VERSION,
        "synced_at": now.isoformat(),
    }


def _compatible_usage_cache(cached_data):
    if (
        not isinstance(cached_data, dict)
        or cached_data.get("cache_version") != USAGE_CACHE_VERSION
        or cached_data.get("price_band_version") != PRICE_BAND_VERSION
        or not isinstance(cached_data.get("samples"), list)
        or not isinstance(cached_data.get("daily_costs"), list)
        or not isinstance(cached_data.get("daily_usage_archive"), list)
    ):
        return None
    return cached_data


def validated_usage_cache(data):
    if not _compatible_usage_cache(data):
        return None
    try:
        if not isinstance(data.get("repair_checked_days", {}), dict):
            return None
        for sample in data["samples"]:
            if not _parse_sample_start(sample) or not isfinite(float(sample["consumption"])):
                return None
        for day in [*data["daily_usage_archive"], *data["daily_costs"]]:
            if date.fromisoformat(day["date"]).isoformat() != day["date"]:
                return None
            if not isfinite(float(day["kwh"])):
                return None
            if not all(isinstance(day.get(key, 0), int) and 0 <= day.get(key, 0) <= 50
                       for key in ("sample_count", "missing_rate_count")):
                return None
            for key in ("kwh", "energy_cost_gbp", "matched_kwh", "cheap_kwh", "negative_kwh",
                        "high_kwh", "total_cost_gbp", "standing_charge_gbp"):
                if day.get(key) is not None and not isfinite(float(day[key])):
                    return None
        for key in ("synced_at", "repair_synced_at", "archive_before", "archive_retry_at"):
            if data.get(key) is not None and datetime.fromisoformat(data[key]).tzinfo is None:
                return None
        for key, stamp in data.get("repair_checked_days", {}).items():
            date.fromisoformat(key)
            datetime.fromisoformat(stamp)
        if not isinstance(data.get("sync_from_mtime", False), bool):
            return None
        if not isinstance(data.get("cost_archive_backfilled", False), bool):
            return None
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        return None
    return data


def samples_for_refresh(cached, samples):
    """Reprice complete touched days, including slots omitted from a partial response."""
    fresh = {}
    for sample in samples:
        start = _parse_sample_start(sample)
        try:
            if start and isfinite(float(sample["consumption"])):
                fresh[start] = sample
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    if cached:
        days = {start.astimezone(UK_TIMEZONE).date() for start in fresh}
        for sample in cached["samples"]:
            start = _parse_sample_start(sample)
            if start and start.astimezone(UK_TIMEZONE).date() in days:
                fresh.setdefault(start, sample)
    return [fresh[start] for start in sorted(fresh)]


def fetch_all_consumption_pages(initial_url):
    samples = []
    next_url = initial_url
    # Up to five years of half-hour readings (about 88,000 records).
    max_pages = 80
    pages_fetched = 0
    seen_urls = set()

    with page_session() as session:
        while next_url and pages_fetched < max_pages:
            if next_url in seen_urls:
                raise OctopusApiError("The API returned a repeated pagination URL.")
            seen_urls.add(next_url)
            try:
                data = get_json(next_url, use_api_key=True, timeout=10, session=session)
            except OctopusApiError as exc:
                if pages_fetched == 0 and exc.status_code == 410:
                    raise MeterConsumptionUnavailable(
                        "Octopus no longer serves consumption for this meter request.", status_code=410,
                    ) from exc
                raise
            page_results = data.get("results")
            if not isinstance(page_results, list) or any(not isinstance(record, dict) for record in page_results):
                raise OctopusApiError("The API returned invalid consumption data.")
            if page_results:
                samples.extend(page_results)

            next_url = data.get("next")
            if next_url is not None and not isinstance(next_url, str):
                raise OctopusApiError("The API returned an invalid pagination URL.")
            pages_fetched += 1

    if next_url:
        raise OctopusApiError("The API returned too many consumption pages.")
    return samples


def build_historical_usage_costs(account_data, usage_samples, *, mpan=None, failures=None):
    period_start, period_end = get_usage_period(usage_samples)
    if not period_start or not period_end:
        return []

    tariff_periods = build_tariff_periods(account_data, period_start, period_end, mpan=mpan)
    rates_by_tariff = {}
    standing_charges_by_tariff = {}
    for period in tariff_periods:
        tariff_code = period["tariff_code"]
        product_code = extract_product_code(tariff_code)
        start, end = period["valid_from"], period["valid_to"]
        try:
            rates_by_tariff.setdefault(tariff_code, []).extend(
                fetch_historical_unit_rates(product_code, tariff_code, start, end)
            )
            standing_charges_by_tariff.setdefault(tariff_code, []).extend(
                fetch_historical_tariff_records(product_code, tariff_code, "standing-charges", start, end)
            )
        except (OctopusApiError, requests.RequestException):
            if failures is not None:
                failures.append((start, end))
            # Other agreements can still be priced. Missing rates remain explicit gaps.
            continue

    return build_daily_costs(usage_samples, tariff_periods, rates_by_tariff, standing_charges_by_tariff)


def fetch_historical_unit_rates(product_code, tariff_code, period_start, period_end):
    if not tariff_code.startswith("E-2R-"):
        try:
            return fetch_historical_tariff_records(
                product_code,
                tariff_code,
                "standard-unit-rates",
                period_start,
                period_end,
            )
        except OctopusApiError as exc:
            if "day and night rates" not in str(exc).lower():
                raise

    day_rates = fetch_historical_tariff_records(
        product_code,
        tariff_code,
        "day-unit-rates",
        period_start,
        period_end,
    )
    night_rates = fetch_historical_tariff_records(
        product_code,
        tariff_code,
        "night-unit-rates",
        period_start,
        period_end,
    )
    return build_dual_register_price_windows(
        day_rates, night_rates, period_start, period_end,
    )


def fetch_historical_tariff_records(product_code, tariff_code, endpoint, period_start, period_end):
    url = (
        f"https://api.octopus.energy/v1/products/{quote(product_code, safe='-')}"
        f"/electricity-tariffs/{quote(tariff_code, safe='-')}/{quote(endpoint, safe='-')}/?"
        + urlencode(
            {
                "period_from": _format_octopus_datetime(period_start),
                "period_to": _format_octopus_datetime(period_end),
                "page_size": 1500,
            }
        )
    )
    return fetch_all_tariff_pages(url)


def fetch_all_tariff_pages(initial_url):
    records = []
    next_url = initial_url
    max_pages = 80
    pages_fetched = 0
    seen_urls = set()

    with page_session() as session:
        while next_url and pages_fetched < max_pages:
            if next_url in seen_urls:
                raise OctopusApiError("The API returned a repeated pagination URL.")
            seen_urls.add(next_url)
            data = get_json(next_url, use_api_key=True, timeout=10, session=session)
            page_results = data.get("results")
            if not isinstance(page_results, list) or any(not isinstance(record, dict) for record in page_results):
                raise OctopusApiError("The API returned invalid tariff data.")
            if page_results:
                records.extend(page_results)

            next_url = data.get("next")
            if next_url is not None and not isinstance(next_url, str):
                raise OctopusApiError("The API returned an invalid pagination URL.")
            pages_fetched += 1

    if next_url:
        raise OctopusApiError("The API returned too many tariff pages.")
    return records


def _format_octopus_datetime(value):
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _has_active_agreement(meter_point, now):
    for agreement in meter_point.get("agreements", []):
        valid_from = agreement.get("valid_from")
        valid_to = agreement.get("valid_to")
        if not valid_from:
            continue

        try:
            start = parse_octopus_datetime(valid_from)
            end = parse_octopus_datetime(valid_to)
        except (TypeError, ValueError):
            continue
        if start <= now and (end is None or now < end):
            return True

    return False


def refresh_history(account_data, cached, now, *, force, older, publish, current):
    """Publish recent readings first. Checkpoint older GB days in bounded chunks."""
    cached, batch = refresh_recent_usage_samples(account_data, cached, now)
    if not batch.samples or not current():
        raise OctopusApiError("No current readings.")
    samples = samples_for_refresh(cached, batch.samples)
    if not samples:
        raise OctopusApiError("No valid readings.")
    failures = []
    costs = build_historical_usage_costs(account_data, samples, mpan=batch.mpan, failures=failures)
    data = merge_usage_history(cached, samples, costs, now, meter_identity=batch.meter_identity)
    retry_at = parse_octopus_datetime(data.get("archive_retry_at"))
    partial = bool(failures)
    if not data["cost_archive_backfilled"] and (not retry_at or now >= retry_at):
        end = parse_octopus_datetime(data.get("archive_before"))
        if end is None or end > now:
            first = get_usage_refresh_start(None, now).astimezone(UK_TIMEZONE)
            end = first.replace(hour=0, minute=0, second=0, microsecond=0)
            if first != end:
                # Reprice the entire oldest local day if recent retention split it.
                end += timedelta(days=1)
        cutoff = (now.astimezone(UK_TIMEZONE) - timedelta(days=USAGE_ARCHIVE_DAYS)).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        data["archive_before"] = end.isoformat()
        data["cost_archive_backfilled"] = end <= cutoff
        publish(data)
        while end > cutoff and current():
            start = max(cutoff, end.astimezone(UK_TIMEZONE) - timedelta(days=366))
            try:
                failures = []
                archive = fetch_daily_usage_archive(
                    account_data, start.astimezone(UTC), end.astimezone(UTC),
                    meter_identity=batch.meter_identity, failures=failures,
                )
            except (OctopusApiError, requests.RequestException):
                data = {**data, "archive_retry_at": (now + timedelta(days=1)).isoformat()}
                partial = True
                break
            data = {**data, "daily_usage_archive": merge_daily_usage_archive(data["daily_usage_archive"], archive, now),
                    "archive_before": start.isoformat(), "archive_retry_at": None,
                    "cost_archive_backfilled": start <= cutoff and not failures}
            if failures:
                data["archive_before"] = end.isoformat()
                data["archive_retry_at"] = (now + timedelta(days=1)).isoformat()
                partial = True
                break
            end = start
            if end > cutoff:
                publish(data)
    if not current():
        raise OctopusApiError("Account changed.")
    try:
        data = recheck_dual_register_costs(account_data, cached, data, batch.mpan, now)
        data = repair_usage_history(account_data, data, now, force=force, older=older)
    except (OctopusApiError, requests.RequestException):
        partial = True
    return data, partial
