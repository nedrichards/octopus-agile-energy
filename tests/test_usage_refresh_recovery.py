import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.ui.main_window import MainWindow
from src.ui.paid_rate_chart import PaidRateChart
from src.ui.preferences_window import PreferencesDialog


class UsageRefreshRecoveryTests(unittest.TestCase):
    def window(self):
        window = SimpleNamespace(
            _closed=False, _usage_epoch=1, _pending_usage=None, usage_refresh_in_progress=False, usage_refresh_attempted=True,
            _usage_refresh_retry_after=100, settings=Mock(), _set_usage_refreshing_label=Mock(),
            _refresh_usage_history_background=Mock(), usage_state_stack=Mock(), _set_usage_loading_state=Mock(),
        )
        window.settings.get_string.return_value = "A-EXAMPLE"
        return window

    def test_retry_is_throttled_but_not_blocked_for_the_session(self):
        window = self.window()
        window.usage_state_stack.get_visible_child_name.return_value = "empty"
        with patch("src.ui.main_window.time", Mock(wraps=time, monotonic=Mock(return_value=99))), \
                patch("src.ui.main_window.threading.Thread") as worker:
            self.assertFalse(MainWindow.refresh_usage_history_background(window))
            worker.assert_not_called()
            self.assertEqual(time.monotonic.__module__, "time")
        with patch("src.ui.main_window.time", Mock(wraps=time, monotonic=Mock(return_value=101))), \
                patch("src.ui.main_window.threading.Thread") as worker:
            self.assertTrue(MainWindow.refresh_usage_history_background(window))
            worker.return_value.start.assert_called_once()
        self.assertEqual(window._usage_refresh_retry_after, 401)
        window._set_usage_loading_state.assert_called_once_with()
        window._set_usage_refreshing_label.assert_called_once_with()

    def test_first_refresh_saves_recent_data_before_fetching_archive(self):
        from datetime import UTC, datetime

        from src.usage_history import MeterSamples, refresh_history

        now = datetime(2026, 12, 1, tzinfo=UTC)
        batch = MeterSamples([{"interval_start": "2026-11-30T00:00:00Z", "consumption": 1}], "meter", "mpan")
        publish = Mock()

        def fetch_archive(*_args, **_kwargs):
            self.assertTrue(publish.called)
            self.assertFalse(publish.call_args_list[0].args[0]["cost_archive_backfilled"])
            return []

        with patch("src.usage_history.refresh_recent_usage_samples", return_value=(None, batch)), \
                patch("src.usage_history.fetch_daily_usage_archive", side_effect=fetch_archive):
            data, partial = refresh_history({}, None, now, force=False, older=False, publish=publish, current=lambda: True)
        self.assertTrue(data["cost_archive_backfilled"])
        self.assertFalse(partial)

    def test_manual_refresh_bypasses_retry_delay_but_not_an_active_worker(self):
        window = self.window()
        with patch("src.ui.main_window.time", Mock(wraps=time, monotonic=Mock(return_value=99))), \
                patch("src.ui.main_window.threading.Thread") as worker:
            self.assertTrue(MainWindow.refresh_usage_history_background(window, force=True))
            self.assertFalse(MainWindow.refresh_usage_history_background(window, force=True))
            worker.return_value.start.assert_called_once()
        window._set_usage_refreshing_label.assert_called_once()

    def test_fresh_cache_avoids_network_even_on_a_later_automatic_check(self):
        window = SimpleNamespace(_usage_cache_is_fresh=Mock(return_value=True),
                                 _finish_usage_history_background_refresh=Mock())
        with patch("src.ui.main_window.get_api_key", return_value="example"), \
                patch("src.ui.main_window.get_account_data") as account, \
                patch("src.ui.main_window.GLib.idle_add") as idle:
            MainWindow._refresh_usage_history_background(window, "A-EXAMPLE", False, 1, False)
        account.assert_not_called()
        idle.assert_called_once_with(window._finish_usage_history_background_refresh, False, False, 1, False, "")

    def test_failed_manual_refresh_restores_timestamp_and_reports_failure(self):
        for failed in (False, True):
            window = SimpleNamespace(
                _closed=False, _usage_epoch=1, _pending_usage=None, usage_refresh_in_progress=True, _usage_synced_at="2026-09-30T08:00:00Z",
                _usage_dashboard_insight={"cached": True}, _refresh_button_waiting_for_usage=True,
                _set_usage_updated_label=Mock(), toast_overlay=Mock(), main_view_stack=Mock(),
                _update_usage_insights=Mock(), header_refresh_button=Mock(),
            )
            window.main_view_stack.get_visible_child_name.return_value = "usage"
            with patch("src.ui.main_window.Adw.Toast.new"):
                MainWindow._finish_usage_history_background_refresh(window, False, failed)
            window._set_usage_updated_label.assert_called_once_with("2026-09-30T08:00:00Z")
            window.header_refresh_button.set_sensitive.assert_called_once_with(True)
            self.assertEqual(window.toast_overlay.add_toast.call_count, int(failed))
            self.assertFalse(window.usage_refresh_in_progress)
            self.assertFalse(window._refresh_button_waiting_for_usage)
            self.assertEqual(window._usage_dashboard_insight, {"cached": True})
            self.assertEqual(window._update_usage_insights.call_count, int(failed))

    def test_fresh_cache_recovers_empty_view_but_leaves_an_active_analysis_alone(self):
        for analysing in (False, True):
            window = SimpleNamespace(
                _closed=False, _usage_epoch=1, _pending_usage=None, usage_refresh_in_progress=True,
                _usage_synced_at=None, _usage_dashboard_insight=None, _usage_analysis_in_progress=analysing,
                _refresh_button_waiting_for_usage=False, _set_usage_updated_label=Mock(),
                main_view_stack=Mock(), _update_usage_insights=Mock(),
            )
            window.main_view_stack.get_visible_child_name.return_value = "usage"
            MainWindow._finish_usage_history_background_refresh(window, False)
            self.assertEqual(window._update_usage_insights.call_count, int(not analysing))

    def test_visible_usage_checks_again_on_the_half_hour(self):
        from datetime import UTC, datetime

        window = SimpleNamespace(_closed=False, update_current_price=Mock(), main_view_stack=Mock(),
                                 _needs_setup=Mock(return_value=False), _next_boundary=datetime.min.replace(tzinfo=UTC), _on_data_fetch_timer=Mock(),
                                 _invalidate_plan=Mock(),
                                 refresh_usage_history_background=Mock(), schedule_next_ui_update=Mock())
        window.main_view_stack.get_visible_child_name.return_value = "usage"
        MainWindow._on_ui_update_timer(window)
        window.refresh_usage_history_background.assert_called_once_with()

    def test_network_recovery_resets_retry_delay_and_checks_visible_usage(self):
        window = SimpleNamespace(_usage_refresh_retry_after=999, _on_data_fetch_timer=Mock(), _needs_setup=Mock(return_value=False),
                                 main_view_stack=Mock(), refresh_usage_history_background=Mock())
        window.main_view_stack.get_visible_child_name.return_value = "usage"
        MainWindow._on_network_changed(window, None, True)
        self.assertEqual(window._usage_refresh_retry_after, 0)
        window.refresh_usage_history_background.assert_called_once_with()


class PaidRateSelectionRetentionTests(unittest.TestCase):
    def test_refresh_preserves_date_when_new_points_are_added_or_removed(self):
        for points, expected in (([("a", 1), ("b", 2), ("c", 3), ("d", 4)], 1),
                                 ([("b", 2), ("c", 3)], 0), ([("c", 3)], 0), ([], 0)):
            chart = SimpleNamespace(
                _changing_periods=False, period=Mock(), period_options=[(None, "All")],
                points=[("a", 1), ("b", 2), ("c", 3)], selected=1,
                _presentation={"periods": {None: {"points": points, "coverage": ""}}},
                coverage=Mock(), coverage_box=Mock(), plot=Mock(),
                _invalidate_static=Mock(), _describe=Mock(),
            )
            chart.period.get_selected.return_value = 0
            PaidRateChart._update(chart)
            self.assertEqual(chart.selected, expected)
            chart.plot.set_visible.assert_called_once_with(len(points) > 1)


class AutoDetectResultTests(unittest.TestCase):
    def window(self):
        return SimpleNamespace(
            _closed=False, _auto_detect_generation=2, _auto_detect_context=Mock(return_value=("current",)),
            _set_auto_detect_status=Mock(), _set_auto_detect_button_state=Mock(),
            _apply_auto_detected_tariff=Mock(return_value=False),
        )

    def test_closed_or_superseded_requests_do_not_change_choices_or_feedback(self):
        for closed, request in ((True, 2), (False, 1)):
            window = self.window()
            window._closed = closed
            PreferencesDialog._finish_auto_detect(window, request, ("current",), ("tariff", "_A", "AGILE"), None)
            window._apply_auto_detected_tariff.assert_not_called()
            window._set_auto_detect_status.assert_not_called()
            window._set_auto_detect_button_state.assert_not_called()

    def test_changed_account_or_manual_choices_discard_success_and_error_results(self):
        for result, error in ((("tariff", "_A", "AGILE"), None), (None, "Network error")):
            window = self.window()
            PreferencesDialog._finish_auto_detect(window, 2, ("old choices",), result, error)
            window._apply_auto_detected_tariff.assert_not_called()
            self.assertIn("Settings changed", window._set_auto_detect_status.call_args.args[0])
            window._set_auto_detect_button_state.assert_called_once_with(True)

    def test_current_result_applies_detected_choices(self):
        window = self.window()
        PreferencesDialog._finish_auto_detect(window, 2, ("current",), ("tariff", "_A", "AGILE"), None)
        window._apply_auto_detected_tariff.assert_called_once_with("tariff", "_A", "AGILE")

    def test_reopening_preferences_waits_for_pending_save(self):
        preferences = Mock()
        preferences._closed = True
        window = SimpleNamespace(preferences_window=preferences, _reopen_preferences=Mock())
        MainWindow.on_preferences_action(window, None, None)
        preferences.when_credentials_saved.assert_called_once_with(window._reopen_preferences)
        preferences.present.assert_not_called()


if __name__ == "__main__":
    unittest.main()
