"""Exercise the hand-offs between pricing, usage storage and the window."""
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.historical_costs import build_daily_costs
from src.octopus_api import OctopusApiError, account_refresh, fetch_pages, get_json
from src.price_cache import rates_cover_expected_horizon
from src.price_logic import (
    active_product,
    current_rate_record,
    find_cheapest_slot,
    find_cheapest_timer_slot,
    infer_tariff_type_from_code,
    normalize_forecast,
)
from src.region_location import LocationPortal
from src.ui.main_window import MainWindow
from src.uk_time import UK_TIMEZONE, sample_start_utc
from src.usage_history import (
    merge_usage_history,
    refresh_history,
    samples_for_refresh,
    validated_usage_cache,
)
from src.usage_insights import build_paid_rate_history, build_usage_insight_data
from src.usage_presentation import add_usage_cost_insights, get_series_trend_pct
from src.usage_seasonality import build_seasonal_usage_insight
from src.utils import CacheManager

START = datetime(2026, 1, 1, tzinfo=UTC)
STEP = timedelta(minutes=30)


def forecast(values, start=START):
    return [{"valid_from": start + i * STEP, "valid_to": start + (i + 1) * STEP, "price_gbp": value}
            for i, value in enumerate(values)]


def rate(value, start=START, end=None):
    return {"valid_from": start.isoformat(), "valid_to": end.isoformat() if end else None, "value_inc_vat": value}


def readings(count, start=START):
    return [{"interval_start": (start + i * STEP).isoformat(), "consumption": 1} for i in range(count)]


class PlanBoundaries(unittest.TestCase):
    def test_weights_both_partial_slots_and_agrees_with_immediate_timer_and_selection(self):
        now = START + timedelta(minutes=29, seconds=30)
        prices = forecast([0.01, 0.01, 0.51, 0.7])
        best = find_cheapest_slot(prices, now, 1, 2)
        self.assertEqual(best["start"], now)
        self.assertEqual(best["end"], now + timedelta(hours=1))
        self.assertAlmostEqual(best["average_price_gbp"], (30.5 * .01 + 29.5 * .51) / 60)
        view, selection = MainWindow._build_plan_presentation(prices, now, 1, 2, START)
        self.assertIn("Now", view["best_window_text"])
        self.assertEqual(view["start_timer_text"], "now")
        self.assertEqual(view["average_price_text"], selection["average_price_text"])
        self.assertEqual(selection["highlight_start"], now)

    def test_matching_display_prices_do_not_change_the_cheapest_start(self):
        prices = forecast([0.1441, 0.1411])
        view, selection = MainWindow._build_plan_presentation(prices, START, 0.5, 1, START)
        self.assertEqual(view["highlight_start"], START + STEP)
        self.assertEqual(view["average_price_text"], "£0.14/kWh")
        self.assertEqual(selection["average_price_text"], "£0.14/kWh")
        self.assertEqual(selection["comparison_text"], "0.30p/kWh more")

    def test_comparisons_distinguish_the_deadline_and_support_later_starts(self):
        prices = forecast([0.10, 0.10, 0.10, 0.10, 0.05])
        _, at_limit = MainWindow._build_plan_presentation(prices, START, 1, 2, START + 2 * STEP)
        _, later = MainWindow._build_plan_presentation(prices, START, 1, 2, START + 3 * STEP)
        self.assertFalse(at_limit["outside_deadline"])
        self.assertTrue(later["outside_deadline"])
        self.assertEqual(later["comparison_text"], "2.50p/kWh less")

    def test_timer_searches_only_distinct_sets_of_windows(self):
        prices = forecast([0.15] * 6)
        with patch("src.ui.main_window.calculate_cheapest_timer_slot", wraps=find_cheapest_timer_slot) as timer:
            self.assertEqual(MainWindow._build_plan_presentation(prices[:1], START, 1, 2, None), (None, None))
            timer.assert_not_called()
            view, _ = MainWindow._build_plan_presentation(prices, START, 1, 2, None)
            timer.assert_called_once()
            self.assertEqual(view["start_timer_text"], "now")
            self.assertEqual(view["finish_timer_text"], "1h")
            timer.reset_mock()
            MainWindow._build_plan_presentation(prices, START, 1.5, 2, None)
            self.assertEqual(timer.call_count, 2)

    def test_last_possible_start_can_beat_every_half_hour_boundary(self):
        for start in (START, datetime(2026, 10, 25, tzinfo=UTC)):
            now = (start + timedelta(minutes=15)).astimezone(UK_TIMEZONE)
            prices = forecast([.5, .4, .3, .2, .1], start)
            best = find_cheapest_slot(prices, now, 1, 2)
            self.assertEqual(best["end"], start + timedelta(hours=2, minutes=15))
            self.assertAlmostEqual(best["average_price_gbp"], .2)
            aligned = find_cheapest_slot(prices, now, 1, 2, whole_hour_starts_only=True)
            self.assertEqual(aligned["start"], start + timedelta(hours=1))
            self.assertEqual(find_cheapest_slot(prices[:-1], now, 1, 2), aligned)

    def test_future_start_can_win_and_immediate_needs_last_partial_rate(self):
        now = START + timedelta(minutes=29)
        prices = forecast([0.01, 0.01, 0.51, 0.02, 0.02])
        self.assertEqual(find_cheapest_slot(prices, now, 1, 3)["start"], START + STEP * 3)
        self.assertIsNone(find_cheapest_slot(prices[:2], now, 1, 1))
        self.assertEqual(find_cheapest_slot(prices[:2], START, 1, 1)["start"], START)

    def test_ties_and_clock_changes_use_elapsed_time(self):
        for start in (datetime(2026, 3, 29, tzinfo=UTC), datetime(2026, 10, 25, tzinfo=UTC),
                      datetime(2026, 10, 25, 1, tzinfo=UTC), START - STEP):
            now = (start + timedelta(minutes=17)).astimezone(UK_TIMEZONE)
            prices = forecast([-0.03] * 49, start)
            slot = find_cheapest_slot(prices, now, 24, 24)
            self.assertEqual(slot["start"], now.astimezone(UTC))
            self.assertEqual(slot["end"] - slot["start"], timedelta(hours=24))
            self.assertAlmostEqual(slot["average_price_gbp"], -0.03)
            self.assertIsNone(find_cheapest_slot(prices[:-1], now, 24, 24))
            self.assertEqual(find_cheapest_slot(prices, now, .5, 2)["start"], now.astimezone(UTC))


class RateBoundaries(unittest.TestCase):
    def test_equivalent_instants_conflicts_and_invalid_shapes(self):
        record = rate(10, START, START + STEP)
        same = {**record, "valid_from": "2026-01-01T01:00:00+01:00"}
        self.assertEqual(normalize_forecast([record, same]), [record])
        conflict = dict(same, value_inc_vat=20)
        for pair in ([record, conflict], [conflict, record]):
            self.assertEqual(normalize_forecast(pair), [])
            self.assertIsNone(current_rate_record([rate(1, START - STEP), *pair], START))
        invalid = [None, {}, rate(float("inf")), rate(10, START.replace(tzinfo=None), START + STEP),
                   rate(10, START + STEP / 2, START + 1.5 * STEP)]
        self.assertEqual(normalize_forecast(invalid), [])
        self.assertFalse(rates_cover_expected_horizon([rate(1, START.replace(tzinfo=None), START + 48 * STEP)], START))
        self.assertEqual(len(normalize_forecast([rate(20)], (START, START + 4 * STEP))), 4)

    def test_half_reading_and_half_rate_are_incomplete(self):
        sample = readings(1)[0]
        self.assertIsNone(sample_start_utc(dict(sample, interval_end=(START + STEP / 2).isoformat())))
        self.assertIsNone(sample_start_utc(readings(1, START + STEP / 2)[0]))
        for agreement, unit in ((STEP, STEP / 2), (STEP / 2, STEP)):
            periods = [{"valid_from": START, "valid_to": START + agreement, "tariff_code": "test"}]
            day, = build_daily_costs([sample], periods, {"test": [rate(5, START, START + unit)]}, {})
            self.assertEqual(day["missing_rate_count"], 1)

    def test_dated_standing_charges_and_catalogue(self):
        active = rate(30, START, START + STEP)
        future = rate(20, START + STEP)
        self.assertEqual(current_rate_record([future, active], START), active)
        self.assertIsNone(current_rate_record([future], START))
        product = {"code": "GO-2026", "available_from": START.isoformat(), "available_to": (START + STEP).isoformat()}
        candidates = [dict(product, code="GO-EXPORT"), dict(product, code="GO-NEXT", available_from=(START + STEP).isoformat()), product]
        for items in (candidates, candidates[::-1]):
            self.assertEqual(active_product(items, "GO", START), product)
        self.assertIsNone(active_product([product, dict(product, code="GO-OTHER")], "GO", START))
        self.assertIsNone(infer_tariff_type_from_code("E-1R-INTELLIGENT-FLUX-A"))
        self.assertIsNone(infer_tariff_type_from_code("E-1R-UNKNOWN-A"))

    def test_second_page_and_loop_guard(self):
        url = "https://api.octopus.energy/v1/products/"
        pages = [{"results": [], "next": url + "?page=2"}, {"results": [{"code": "GO"}]}]
        with patch("src.octopus_api.get_json", side_effect=pages):
            self.assertEqual(list(fetch_pages(url)), [{"code": "GO"}])
        with patch("src.octopus_api.get_json", return_value={"results": [], "next": url}), \
                self.assertRaises(OctopusApiError):
            list(fetch_pages(url))


class UsageBoundaries(unittest.TestCase):
    def test_complementary_samples_reprice_whole_day_and_invalidate_corrections(self):
        now = START + timedelta(days=1)
        samples = readings(48)
        cache = merge_usage_history(None, samples[:-1], [], now)
        combined = samples_for_refresh(cache, samples[-1:])
        self.assertEqual(combined, samples)
        periods = [{"valid_from": START, "valid_to": now, "tariff_code": "test"}]
        costs = build_daily_costs(combined, periods, {"test": [rate(10)]}, {})
        data = merge_usage_history(cache, combined, costs, now)
        self.assertEqual(data["daily_costs"][0]["sample_count"], 48)
        self.assertAlmostEqual(data["daily_usage_archive"][0]["energy_cost_gbp"], 4.8)
        correction = dict(samples[0], consumption=0)
        data = merge_usage_history(data, [correction], [], now)
        self.assertEqual(data["daily_costs"], [])
        self.assertEqual(data["daily_usage_archive"], [{"date": "2026-01-01", "kwh": 47, "sample_count": 48}])

    def test_archive_precedence_calendar_gaps_and_late_readings(self):
        days = [{"date": (START + timedelta(days=i)).date().isoformat(), "sample_count": 48,
                 "kwh": 10, "matched_kwh": 10, "energy_cost_gbp": -1} for i in range(60)]
        history = build_paid_rate_history([*days, dict(days[30], sample_count=1)], "2026-03-02T12:00:00Z")
        self.assertEqual([price for day, price in history if price is not None], [-10] * 31)
        months = build_seasonal_usage_insight([days[0], days[-1]], "2026-03-02T12:00:00Z")["chart_months"]
        self.assertIsNone(months[1]["average_kwh"])
        insight = build_usage_insight_data(readings(48 * 7), "2026-01-11T12:00:00Z")
        self.assertIn("2026-01-07", insight["summary"])
        self.assertNotIn("2026-01-10", insight["summary"])
        self.assertIsNone(get_series_trend_pct([0] * 7 + [2] * 7))
        self.assertEqual(get_series_trend_pct([1] * 7 + [4] * 7), 300)
        self.assertEqual(add_usage_cost_insights(insight, [], 0.2, None)["daily_total_cost_text"], "—")
        self.assertEqual(add_usage_cost_insights(insight, [], None, None)["daily_cost_text"], "—")

    def test_one_warm_batch_and_archive_retry(self):
        samples = readings(48)
        now = START + timedelta(days=1)
        agreement = {"tariff_code": "E-1R-AGILE-TEST-A", "valid_from": START.isoformat()}
        account = {"properties": [{"electricity_meter_points": [{"mpan": "test", "agreements": [agreement],
                                                                 "meters": [{"serial_number": "synthetic"}]}]}]}
        with patch("src.usage_history.fetch_all_consumption_pages", return_value=samples) as usage, \
                patch("src.usage_history.fetch_all_tariff_pages", return_value=[rate(10)]) as tariff, \
                patch("src.usage_history.fetch_daily_usage_archive", side_effect=[[], OctopusApiError("offline")]) as archive:
            data, partial = refresh_history(account, None, now, force=False, older=False, publish=Mock(), current=lambda: True)
            self.assertTrue(partial)
            self.assertEqual(archive.call_count, 2)
            self.assertEqual(data["archive_before"], archive.call_args_list[0].args[1].astimezone(UK_TIMEZONE).isoformat())
            usage.reset_mock()
            tariff.reset_mock()
            data, _ = refresh_history(account, data, now + STEP, force=False, older=False, publish=Mock(), current=lambda: True)
            self.assertEqual(usage.call_count, 1)
            self.assertEqual(tariff.call_count, 2)
            self.assertIn("standard-unit-rates", tariff.call_args_list[0].args[0])
            self.assertIn("standing-charges", tariff.call_args_list[1].args[0])
            self.assertEqual(archive.call_count, 2)

    def test_cancellation_stops_pages_and_reuses_session(self):
        url = "https://api.octopus.energy/v1/products/"
        with patch("src.octopus_api.requests.Session") as factory, patch("src.octopus_api.get_api_key") as lookup:
            session = factory.return_value.__enter__.return_value
            session.get.return_value.json.return_value = {}
            with account_refresh("synthetic", Mock(side_effect=[True, True, False])):
                for _ in range(2):
                    get_json(url, use_api_key=True)
                with self.assertRaises(OctopusApiError):
                    get_json(url, use_api_key=True)
            self.assertEqual(session.get.call_count, 2)
            lookup.assert_not_called()

    def test_bad_shapes_and_interrupted_write_preserve_previous_data(self):
        data = merge_usage_history(None, readings(1), [], START)
        self.assertTrue(validated_usage_cache(data))
        for invalid in ([], dict(data, daily_costs=[{}]), dict(data, archive_before="bad"), dict(data, cache_version=-1)):
            self.assertIsNone(validated_usage_cache(invalid))
        with tempfile.TemporaryDirectory() as folder:
            cache = CacheManager(folder)
            self.assertTrue(cache.set("key", data))
            file, = Path(folder).glob("*.json")
            inode = file.stat().st_ino
            self.assertTrue(cache.set("key", dict(data)))
            self.assertEqual(file.stat().st_ino, inode)
            with patch("src.utils.os.replace", side_effect=OSError):
                self.assertFalse(cache.set("key", {"replacement": True}))
            self.assertFalse(cache.set("key", {"replacement": True}, current=lambda: False))
            self.assertEqual(cache.get("key")[0], data)
            cache.discard("key")
            self.assertIsNone(cache.get("key")[0])

    def test_forced_refresh_keeps_latest_account_and_repair_scope(self):
        window = SimpleNamespace(_closed=False, _pending_usage=None, usage_refresh_in_progress=True,
                                 _usage_epoch=3, refresh_usage_history_background=Mock(return_value=True))
        for older in (False, True, False):
            MainWindow.refresh_usage_history_background(window, force=True, older=older)
        MainWindow._finish_usage_history_background_refresh(window, True, epoch=2)
        window.refresh_usage_history_background.assert_called_once_with(force=True, older=True)

    def test_an_estimate_change_does_not_rebuild_history_or_reread_credentials(self):
        data = merge_usage_history(None, readings(48 * 7), [], START + 7 * timedelta(days=1))
        window = SimpleNamespace(_get_usage_cache=Mock(return_value=(data, 12)), cache_manager=Mock(),
                                 _apply_usage_dashboard_result=Mock())
        window.cache_manager.get.return_value = (None, None)
        previous = ("test", 12, data["synced_at"], "tariff", 0.4, None)
        with patch("src.ui.main_window.build_usage_dashboard_data") as build, \
                patch("src.ui.main_window.get_api_key") as lookup, patch("src.ui.main_window.GLib.idle_add") as idle:
            MainWindow._load_usage_dashboard_background(
                window, 1, "test", "tariff", forecast([.1]), previous,
                {"avg_daily_kwh": 10},
            )
        result = idle.call_args.args[3]
        self.assertEqual(result["insight"]["daily_cost_text"], "£1.00/day")
        self.assertTrue(result["reuse"])
        build.assert_not_called()
        lookup.assert_not_called()

    def test_failed_credentials_do_not_commit_an_account_change(self):
        dialog = Mock()
        dialog.settings.get_string.return_value = "A-EXAMPLE"
        window = SimpleNamespace(_closed=False, preferences_window=dialog, _apply_account_changes=Mock())
        MainWindow._on_preferences_credentials_saved(window, False)
        dialog.settings.apply.assert_not_called()
        window._apply_account_changes.assert_not_called()
        dialog.present.assert_called_once_with(window)

    def test_restarting_reads_the_last_successful_check_and_retirement_clears_both_stores(self):
        with tempfile.TemporaryDirectory() as folder:
            usage = CacheManager(str(Path(folder) / "usage"))
            legacy = CacheManager(str(Path(folder) / "legacy"))
            key = "octopus_usage_example"
            data = merge_usage_history(None, readings(1), [], START)
            window = SimpleNamespace(usage_cache_manager=usage, cache_manager=legacy, _usage_account="example",
                                     _usage_memory=None, _validated_history=None, _closed=False, _usage_epoch=1,
                                     _finish_usage_history_background_refresh=Mock())
            window._get_usage_cache = lambda key: MainWindow._get_usage_cache(window, key)
            legacy.set(key, data)
            with patch("src.ui.main_window.get_api_key", return_value="synthetic"), \
                    patch("src.ui.main_window.get_account_data", return_value={}), \
                    patch("src.ui.main_window.refresh_history", return_value=(data, False)), \
                    patch("src.ui.main_window.GLib.idle_add") as idle:
                MainWindow._refresh_usage_history_background(window, "example", True, 1, False)
                self.assertTrue(idle.call_args.args[1])
                self.assertFalse(idle.call_args.args[2])
            window.usage_cache_manager = CacheManager(usage.cache_dir)
            payload, stamp = window._get_usage_cache(key)
            self.assertEqual(payload["synced_at"], datetime.fromtimestamp(stamp, UTC).isoformat())
            window._usage_account = "other"
            MainWindow._retire_usage(window, "example")
            self.assertIsNone(usage.get(key)[0])
            self.assertIsNone(legacy.get(key)[0])

    def test_location_timeout_and_late_fix(self):
        portal = LocationPortal(Mock(), Mock())
        portal._timeout()
        portal._finish("_A")
        portal.on_error.assert_called_once()
        portal.on_region.assert_not_called()
