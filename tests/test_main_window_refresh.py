import sys
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.price_bands import PRICE_BAND_VERSION
from src.price_logic import normalize_forecast
from src.ui.main_window import MainWindow
from src.usage_history import USAGE_CACHE_VERSION


class PriceRefreshCoordinationTests(unittest.TestCase):
    def test_known_dual_forecast_reuses_one_session_without_requesting_standard_rates(self):
        window = SimpleNamespace(
            _format_octopus_datetime=MainWindow._format_octopus_datetime, cache_manager=Mock(),
            _is_current_fetch=Mock(return_value=True), _process_and_set_prices=Mock(),
            _finish_price_refresh=Mock(), _show_error_if_current=Mock(),
        )
        window._fetch_dual_register_rates = lambda *args: MainWindow._fetch_dual_register_rates(window, *args)
        rates = [{"valid_from": "2024-01-01T00:00:00Z", "valid_to": None, "value_inc_vat": 20}]
        with patch("src.ui.main_window.requests.get") as standard, \
                patch("src.ui.main_window.fetch_pages", return_value=rates) as pages, \
                patch("src.ui.main_window.GLib.idle_add") as idle:
            MainWindow.fetch_price_data(window, True, 1, ("E-2R-PRODUCT-H", "DUAL", "_H"))
        standard.assert_not_called()
        day, night = pages.call_args_list
        self.assertIn("/day-unit-rates/", day.args[0])
        self.assertIn("/night-unit-rates/", night.args[0])
        self.assertIs(day.kwargs["session"], night.kwargs["session"])
        window._process_and_set_prices.assert_called_once()
        idle.assert_called_once_with(window._finish_price_refresh, 1, "complete")

    def test_duplicate_automatic_refresh_is_ignored(self):
        window = SimpleNamespace(
            price_refresh_in_progress=True,
            _fetch_generation=4,
            _price_refresh_queued=False,
            _queued_price_refresh_force=False,
            _get_price_setup_issue=Mock(return_value=None),
        )

        started = MainWindow.refresh_price(window, force=False)

        self.assertFalse(started)
        self.assertEqual(window._fetch_generation, 4)
        self.assertFalse(window._price_refresh_queued)

    def test_in_flight_refresh_is_invalidated_and_coalesced(self):
        window = SimpleNamespace(
            price_refresh_in_progress=True,
            _fetch_generation=4,
            _price_refresh_queued=False,
            _queued_price_refresh_force=False,
            _get_price_setup_issue=Mock(return_value=None),
        )

        started = MainWindow.refresh_price(window, force=True)

        self.assertFalse(started)
        self.assertEqual(window._fetch_generation, 5)
        self.assertTrue(window._price_refresh_queued)
        self.assertTrue(window._queued_price_refresh_force)

    def test_finishing_refresh_starts_single_queued_forced_refresh(self):
        window = SimpleNamespace(
            price_refresh_in_progress=True,
            _price_refresh_queued=True,
            _queued_price_refresh_force=True,
            refresh_price=Mock(),
            _is_current_fetch=Mock(return_value=True),
            _schedule_price_refresh_after_result=Mock(),
        )

        keep_source = MainWindow._finish_price_refresh(window, 4)

        self.assertFalse(keep_source)
        self.assertFalse(window.price_refresh_in_progress)
        self.assertFalse(window._price_refresh_queued)
        self.assertFalse(window._queued_price_refresh_force)
        window.refresh_price.assert_called_once_with(force=True)
        window._schedule_price_refresh_after_result.assert_not_called()

    def test_due_watchdog_starts_forced_refresh(self):
        now = datetime(2026, 7, 25, 16, 30, tzinfo=UTC)
        window = SimpleNamespace(
            _next_price_refresh_at=now - timedelta(minutes=1),
            _needs_setup=Mock(return_value=False),
            price_refresh_in_progress=False,
            network_monitor=Mock(),
            refresh_price=Mock(return_value=True),
        )
        window.network_monitor.get_network_available.return_value = True

        with patch("src.ui.main_window.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = now
            keep_source = MainWindow._on_data_fetch_timer(window)

        self.assertTrue(keep_source)
        window.refresh_price.assert_called_once_with(force=True)
        self.assertIsNone(window._next_price_refresh_at)

    def test_due_watchdog_waits_for_in_flight_refresh(self):
        now = datetime(2026, 7, 25, 16, 30, tzinfo=UTC)
        due_at = now - timedelta(minutes=1)
        window = SimpleNamespace(
            _next_price_refresh_at=due_at,
            _needs_setup=Mock(return_value=False),
            price_refresh_in_progress=True,
            network_monitor=Mock(),
            refresh_price=Mock(),
        )
        window.network_monitor.get_network_available.return_value = True

        with patch("src.ui.main_window.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = now
            keep_source = MainWindow._on_data_fetch_timer(window)

        self.assertTrue(keep_source)
        window.refresh_price.assert_not_called()
        self.assertEqual(window._next_price_refresh_at, due_at)

    def test_transient_failure_backs_off_until_next_release(self):
        now = datetime(2026, 7, 25, 16, 30, tzinfo=UTC)
        window = SimpleNamespace(
            _price_retry_attempt=0,
            _next_price_refresh_at=None,
        )

        with (
            patch("src.ui.main_window.datetime") as mocked_datetime,
            patch("src.ui.main_window.next_price_release_check") as next_release,
        ):
            mocked_datetime.now.return_value = now
            next_release.return_value = now + timedelta(days=1)
            for attempt, delay in enumerate((120, 300, 600, 1200, 1800, 3600, 7200, 14400, 28800, 57600), start=1):
                MainWindow._schedule_price_refresh_after_result(window, "retryable-error")
                self.assertEqual(window._price_retry_attempt, attempt)
                self.assertEqual(window._next_price_refresh_at, now + timedelta(seconds=delay))

            MainWindow._schedule_price_refresh_after_result(window, "retryable-error")

        self.assertEqual(window._price_retry_attempt, 0)
        self.assertEqual(window._next_price_refresh_at, now + timedelta(days=1))

    def test_incomplete_retry_does_not_delay_release_and_resets_backoff(self):
        now = datetime(2026, 7, 25, 15, 0, tzinfo=UTC)
        window = SimpleNamespace(_price_retry_attempt=6, current_price_data={}, status_label=Mock())
        with patch("src.ui.main_window.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = now
            MainWindow._schedule_price_refresh_after_result(window, "incomplete")
        self.assertEqual(window._next_price_refresh_at, now + timedelta(minutes=1))
        self.assertEqual(window._price_retry_attempt, 0)
        window.status_label.set_text.assert_called_once_with(
            "The forecast is incomplete. The app will retry automatically."
        )

    def test_success_resets_extended_backoff(self):
        window = SimpleNamespace(_price_retry_attempt=8)
        MainWindow._schedule_price_refresh_after_result(window, "complete")
        self.assertEqual(window._price_retry_attempt, 0)

    def test_retry_delay_is_elapsed_time_across_clock_changes(self):
        from src.uk_time import UK_TIMEZONE

        for now in (
            datetime(2026, 3, 29, 0, 30, tzinfo=UTC),
            datetime(2026, 10, 25, 0, 30, tzinfo=UTC),
        ):
            with self.subTest(now=now), patch("src.ui.main_window.datetime") as mocked_datetime:
                mocked_datetime.now.return_value = now.astimezone(UK_TIMEZONE)
                window = SimpleNamespace(_price_retry_attempt=6)
                MainWindow._schedule_price_refresh_after_result(window, "retryable-error")
                self.assertEqual(window._next_price_refresh_at, now + timedelta(hours=2))

    def test_due_watchdog_does_not_fetch_while_offline(self):
        now = datetime(2026, 7, 25, 16, 30, tzinfo=UTC)
        due_at = now - timedelta(minutes=1)
        window = SimpleNamespace(
            _next_price_refresh_at=due_at,
            _needs_setup=Mock(return_value=False),
            price_refresh_in_progress=False,
            network_monitor=Mock(),
            refresh_price=Mock(),
        )
        window.network_monitor.get_network_available.return_value = False

        with patch("src.ui.main_window.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = now
            MainWindow._on_data_fetch_timer(window)

        window.refresh_price.assert_not_called()
        self.assertEqual(window._next_price_refresh_at, due_at)


class PriceProcessingTests(unittest.TestCase):
    def test_empty_configured_price_data_uses_unavailable_state(self):
        window = SimpleNamespace(
            all_prices=[],
            _show_current_price_unavailable=Mock(),
        )

        MainWindow.update_current_price(window)

        window._show_current_price_unavailable.assert_called_once_with(
            "No price data is currently available. The app will retry automatically.",
        )

    def test_future_only_prices_remain_visible_in_unavailable_state(self):
        now = datetime(2026, 7, 25, 15, 30, tzinfo=UTC)
        future_price = {
            "valid_from": now + timedelta(minutes=30),
            "valid_to": now + timedelta(hours=1),
            "price_gbp": 0.2,
        }
        window = SimpleNamespace(
            all_prices=[future_price],
            chart_prices=[],
            get_width=Mock(return_value=700),
            settings=Mock(),
            _show_current_price_unavailable=Mock(),
            update_display=Mock(),
        )

        with patch("src.ui.main_window.datetime") as mocked_datetime:
            mocked_datetime.now.return_value = now
            MainWindow.update_current_price(window)

        self.assertEqual(window.chart_prices, [future_price])
        window._show_current_price_unavailable.assert_called_once_with(
            "No rate covers the current half-hour. The app will retry automatically.",
            [future_price],
        )
        window.update_display.assert_not_called()

    def test_transient_refresh_error_preserves_a_valid_current_price(self):
        window = SimpleNamespace(
            _is_current_fetch=Mock(return_value=True),
            update_current_price=Mock(),
            current_price_data=None,
            status_label=Mock(),
            show_error=Mock(),
        )

        def restore_current_price():
            window.current_price_data = {"price_gbp": 0.2}

        window.update_current_price.side_effect = restore_current_price
        MainWindow._show_error_if_current(window, "Network error", 7, True)

        window.show_error.assert_not_called()
        window.status_label.set_text.assert_called_once_with(
            "Network error Existing prices remain available while the app retries."
        )

    def test_invalid_and_non_finite_rates_are_skipped_and_valid_rates_sorted(self):
        raw_rates = [
            {"valid_from": "2026-07-01T00:30:00Z", "valid_to": "2026-07-01T01:00:00Z", "value_inc_vat": 20},
            {"valid_from": "2026-07-01T00:00:00Z", "valid_to": "2026-07-01T00:30:00Z", "value_inc_vat": 10},
            {"valid_from": "2026-07-01T01:00:00Z", "valid_to": "2026-07-01T01:30:00Z", "value_inc_vat": float("nan")},
            {"valid_from": None, "valid_to": "2026-07-01T02:00:00Z", "value_inc_vat": 30},
        ]

        with patch("src.ui.main_window.GLib.idle_add") as idle_add:
            MainWindow._process_and_set_prices(SimpleNamespace(_apply_processed_prices=Mock()), normalize_forecast(raw_rates), 7)

        processed = idle_add.call_args.args[1]
        self.assertEqual([price["price_gbp"] for price in processed], [0.1, 0.2])
        self.assertEqual(processed[0]["valid_from"], datetime(2026, 7, 1, tzinfo=UTC))

    def test_error_detail_ignores_non_object_json(self):
        response = Mock()
        response.json.return_value = []

        self.assertEqual(MainWindow._get_response_detail(response), "")

    def test_half_hour_filter_ignores_malformed_and_non_half_hour_records(self):
        valid = {"valid_from": "2026-07-01T00:00:00+00:00", "valid_to": "2026-07-01T00:30:00+00:00", "value_inc_vat": 10}
        rates = [
            {"valid_from": "2026-07-01T01:00:00Z", "valid_to": None},
            {"valid_from": "2026-07-01T00:30:00Z", "valid_to": "2026-07-01T01:30:00Z"},
            valid,
        ]

        self.assertEqual(normalize_forecast(rates), [valid])


class PlanWorkspaceTests(unittest.TestCase):
    def test_ctrl_f_action_opens_plan_workspace(self):
        window = SimpleNamespace(
            main_view_stack=Mock(),
            duration_spin_button=Mock(),
        )

        MainWindow.on_find_cheapest_action(window, None, None)

        window.main_view_stack.set_visible_child_name.assert_called_once_with("plan")

    def test_input_change_only_recalculates_while_plan_is_visible(self):
        window = SimpleNamespace(
            main_view_stack=Mock(),
            duration_spin_button=Mock(),
            start_within_spin_button=Mock(),
            _update_find_cheapest_settings=Mock(),
            find_cheapest_slot=Mock(),
        )
        window.main_view_stack.get_visible_child_name.return_value = "prices"

        MainWindow.on_find_cheapest_slot_triggered(window, None)

        window._update_find_cheapest_settings.assert_called_once_with()
        window.find_cheapest_slot.assert_not_called()

        window.main_view_stack.get_visible_child_name.return_value = "plan"
        window.duration_spin_button.get_value.return_value = 1.5
        window.start_within_spin_button.get_value_as_int.return_value = 8

        MainWindow.on_find_cheapest_slot_triggered(window, None)

        window.find_cheapest_slot.assert_called_once_with(1.5, 8)

    @patch("src.ui.main_window.GLib.idle_add")
    def test_switching_workspace_remeasures_the_adaptive_layout(self, idle_add):
        stack = Mock()
        stack.get_visible_child_name.return_value = "prices"
        window = SimpleNamespace(
            _queue_adaptive_layout=Mock(), _plan_timer_id=None, _needs_setup=Mock(return_value=False),
            best_slot_start_time=None,
            settings=Mock(),
        )

        MainWindow.on_visible_tab_changed(window, stack, None)

        window._queue_adaptive_layout.assert_called_once_with()
        idle_add.assert_not_called()
        window.settings.set_string.assert_called_once_with("selected-main-view", "prices")

    def test_saved_workspace_is_restored_when_valid(self):
        settings = Mock()
        settings.get_string.return_value = "plan"
        window = SimpleNamespace(settings=settings)

        self.assertEqual(MainWindow._get_saved_main_view_name(window), "plan")

    def test_unknown_saved_workspace_falls_back_to_prices(self):
        settings = Mock()
        settings.get_string.return_value = "retired-experiment"
        window = SimpleNamespace(settings=settings)

        self.assertEqual(MainWindow._get_saved_main_view_name(window), "prices")

    def test_price_chart_selection_does_not_change_plan_comparison(self):
        price_chart = Mock()
        plan_chart = Mock()
        window = SimpleNamespace(
            plan_price_chart=plan_chart,
            plan_comparison_start_time=None,
            _update_plan_comparison=Mock(),
        )

        MainWindow.on_chart_click(window, price_chart, 0)

        self.assertIsNone(window.plan_comparison_start_time)
        window._update_plan_comparison.assert_not_called()

    def test_plan_chart_selection_uses_selected_half_hour(self):
        selected_time = object()
        plan_chart = Mock()
        plan_chart.prices = [{"valid_from": selected_time}]
        window = SimpleNamespace(
            plan_price_chart=plan_chart,
            plan_comparison_start_time=None,
            _update_plan_comparison=Mock(),
        )

        MainWindow.on_chart_click(window, plan_chart, 0)

        self.assertIs(window.plan_comparison_start_time, selected_time)
        window._update_plan_comparison.assert_called_once_with()

    def test_window_size_notification_remeasures_the_adaptive_layout(self):
        window = SimpleNamespace(_queue_adaptive_layout=Mock())

        MainWindow.on_window_width_changed(window, None, None)

        window._queue_adaptive_layout.assert_called_once_with()


class UsageRefreshTests(unittest.TestCase):
    def test_long_usage_ranges_select_the_requested_number_of_months(self):
        months = [
            {
                "month_start": f"{2020 + index // 12:04d}-{index % 12 + 1:02d}-01",
                "average_kwh": float(index + 1),
                "day_count": 28,
                "expected_days": 28,
            }
            for index in range(72)
        ]
        insight = {"seasonal": {"chart_months": months}}

        for mode, expected_months in (
            ("12-months", 12),
            ("24-months", 24),
            ("5-years", 60),
        ):
            window = SimpleNamespace(usage_period_mode=mode, usage_graph_mode="kwh")
            points, dates, unit, daily_data, rolling = MainWindow._get_usage_chart_series(
                window,
                insight,
                [],
            )
            self.assertEqual(len(points), expected_months)
            self.assertEqual(len(dates), expected_months)
            self.assertEqual(len(daily_data), expected_months)
            self.assertEqual(len(rolling), expected_months)
            self.assertEqual(unit, "kWh")

    def test_old_usage_cache_is_not_fresh_without_seasonal_archive(self):
        window = SimpleNamespace(
            _get_usage_cache=Mock(
                return_value=(
                    {
                        "cache_version": USAGE_CACHE_VERSION - 1,
                        "price_band_version": PRICE_BAND_VERSION,
                        "samples": [],
                        "daily_costs": [],
                    },
                    100.0,
                )
            )
        )

        with patch("src.ui.main_window.time", Mock(wraps=time, time=Mock(return_value=101.0))):
            self.assertFalse(MainWindow._usage_cache_is_fresh(window, "A-TEST"))

    def test_current_usage_cache_with_archive_can_be_fresh(self):
        window = SimpleNamespace(
            _get_usage_cache=Mock(
                return_value=(
                    {
                        "cache_version": USAGE_CACHE_VERSION,
                        "price_band_version": PRICE_BAND_VERSION,
                        "samples": [],
                        "daily_costs": [],
                        "daily_usage_archive": [],
                        "cost_archive_backfilled": True,
                    },
                    100.0,
                )
            )
        )

        with patch("src.ui.main_window.time", Mock(wraps=time, time=Mock(return_value=101.0))):
            self.assertTrue(MainWindow._usage_cache_is_fresh(window, "A-TEST"))
            window._get_usage_cache.return_value[0]["cost_archive_backfilled"] = False
            self.assertFalse(MainWindow._usage_cache_is_fresh(window, "A-TEST"))

    def test_seasonal_view_keeps_cost_modes_disabled(self):
        window = SimpleNamespace(
            usage_period_mode="12-months",
            usage_graph_mode="kwh",
            _usage_dashboard_insight={"chart_series": {("recent", "energy_cost_gbp"): ([1.0],)}},
            usage_energy_cost_button=Mock(),
            usage_total_cost_button=Mock(),
            usage_kwh_button=Mock(),
        )

        MainWindow._update_usage_cost_controls(window)

        window.usage_energy_cost_button.set_sensitive.assert_called_once_with(False)
        window.usage_total_cost_button.set_sensitive.assert_called_once_with(False)


if __name__ == "__main__":
    unittest.main()
