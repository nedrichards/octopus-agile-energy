import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.ui.preferences_window import PreferencesDialog
from src.ui.setup_window import SetupWindow


class PreferencesCredentialTests(unittest.TestCase):
    def window(self):
        window = SimpleNamespace(
            _api_key_dirty=False, _credential_revision=0, _closed=False,
            _credential_save_pending=False, _credential_save_callbacks=[],
            _set_auto_detect_status=Mock(), api_key_entry=Mock(),
        )
        window._save_api_key_entry = lambda callback: PreferencesDialog._save_api_key_entry(window, callback)
        window._finish_credential_save = lambda saved: PreferencesDialog._finish_credential_save(window, saved)
        return window

    @patch("src.ui.preferences_window.save_api_key_async")
    def test_keyring_write_is_deferred_and_account_action_waits_for_completion(self, save):
        window = self.window()
        PreferencesDialog.on_api_key_changed(window, Mock())
        save.assert_not_called()
        self.assertTrue(window._api_key_dirty)
        window.api_key_entry.get_text.return_value = " secret-key "
        callback = Mock()
        window._save_api_key_entry(callback)
        self.assertTrue(window._credential_save_pending)
        self.assertTrue(window._api_key_dirty)
        callback.assert_not_called()
        self.assertEqual(save.call_args.args[0], "secret-key")
        save.call_args.args[1](True)
        self.assertFalse(window._api_key_dirty)
        callback.assert_called_once_with(True)
        window._save_api_key_entry(callback)
        save.assert_called_once()

    @patch("src.ui.preferences_window.save_api_key_async")
    def test_edited_key_is_saved_again_before_releasing_waiting_actions(self, save):
        window = self.window()
        window._api_key_dirty = True
        window.api_key_entry.get_text.return_value = "first"
        callback = Mock()
        window._save_api_key_entry(callback)
        window.api_key_entry.get_text.return_value = "second"
        save.call_args.args[1](True)
        callback.assert_not_called()
        self.assertEqual(save.call_args.args[0], "second")
        save.call_args.args[1](True)
        callback.assert_called_once_with(True)

    def test_late_lookup_does_not_replace_user_edits_or_a_saved_key(self):
        for dirty, revision in ((True, 0), (False, 1)):
            window = self.window()
            window._api_key_dirty, window._credential_revision = dirty, revision
            PreferencesDialog._apply_existing_api_key(window, "old")
            window.api_key_entry.set_text.assert_not_called()

    def test_close_cancels_location_and_saves_credentials_asynchronously(self):
        location_portal = Mock()
        window = SimpleNamespace(location_portal=location_portal, _save_api_key_entry=Mock())
        PreferencesDialog.on_closed(window, None)
        location_portal.cancel.assert_called_once_with()
        self.assertIsNone(window.location_portal)
        window._save_api_key_entry.assert_called_once()
        self.assertTrue(window._closed)

    def test_changing_tariff_type_invalidates_old_catalogue_before_saving(self):
        window = SimpleNamespace(
            _closed=False, _load_generation=1, settings=Mock(),
            TARIFF_TYPE_CODES=PreferencesDialog.TARIFF_TYPE_CODES, tariff_type_row=Mock(),
            tariff_row=Mock(), region_to_tariffs={"_A": ["old"]}, _update_dropdowns_ui=Mock(),
            _get_selected_string=Mock(return_value="Intelligent Go"), _save_api_key_entry=Mock(),
            _show_load_error=Mock(), load_tariffs_and_regions=Mock(),
        )
        window._is_current_load = lambda request: PreferencesDialog._is_current_load(window, request)

        PreferencesDialog.on_tariff_type_selected(window, None, None)
        PreferencesDialog._apply_tariff_data(window, {"_A": ["old"]}, 1)
        PreferencesDialog._show_load_error_if_current(window, "old error", 1)
        self.assertEqual(window.region_to_tariffs, {})
        window._update_dropdowns_ui.assert_not_called()
        window._show_load_error.assert_not_called()
        window.load_tariffs_and_regions.assert_not_called()

        saved = window._save_api_key_entry.call_args.args[0]
        saved(True)
        window.load_tariffs_and_regions.assert_called_once_with()

    @patch("src.ui.preferences_window.threading.Thread")
    def test_usage_refresh_captures_account_before_starting_worker(self, thread):
        window = SimpleNamespace(
            _closed=False, settings=Mock(), _set_usage_status=Mock(), _refresh_usage_history=Mock(),
        )
        window.settings.get_string.return_value = " A-EXAMPLE "
        PreferencesDialog._start_usage_refresh_after_save(window, True)
        self.assertEqual(thread.call_args.kwargs["args"], ("A-EXAMPLE",))
        thread.return_value.start.assert_called_once_with()

    @patch("src.ui.preferences_window.GLib.idle_add")
    @patch("src.ui.preferences_window.repair_usage_history")
    @patch("src.ui.preferences_window.merge_usage_history")
    @patch("src.ui.preferences_window.refresh_recent_usage_samples")
    @patch("src.ui.preferences_window.get_account_data")
    def test_usage_refresh_writes_to_the_account_it_fetched(self, account, samples, merge, repair, _idle):
        window = SimpleNamespace(
            settings=Mock(), usage_cache_manager=Mock(), _build_historical_usage_costs_for_cache=Mock(),
            _fetch_daily_usage_archive_for_cache=Mock(), _set_usage_status=Mock(),
            _set_refresh_usage_button_state=Mock(),
        )
        window.settings.get_string.return_value = "A-NEW"
        window.usage_cache_manager.get.return_value = {"samples": []}, 1
        samples.return_value = None, SimpleNamespace(samples=[{}], mpan="mpan", meter_identity=("mpan", "serial"))
        repair.return_value = {"samples": [{}]}

        PreferencesDialog._refresh_usage_history(window, "A-ORIGINAL")

        account.assert_called_once_with("A-ORIGINAL")
        window.usage_cache_manager.get.assert_called_once_with("octopus_usage_A-ORIGINAL")
        window.usage_cache_manager.set.assert_called_once_with("octopus_usage_A-ORIGINAL", repair.return_value)
        merge.assert_called_once()


class SetupCredentialTests(unittest.TestCase):
    def test_closing_completed_setup_refreshes_the_main_window(self):
        window = SimpleNamespace(
            location_portal=None, _manual_api_key_dirty=False, _credential_save_pending=False,
            _account_credential_save_pending=False, stack=Mock(), on_complete=Mock(),
        )
        window.stack.get_visible_child_name.return_value = "complete"
        self.assertFalse(SetupWindow.on_close_request(window, None))
        window.on_complete.assert_called_once_with()

    def test_unsaved_intelligent_go_key_enables_the_load_button(self):
        window = SimpleNamespace(
            _api_key_available=False, settings=Mock(), manual_api_group=Mock(),
            manual_api_key_entry=Mock(), manual_finish_button=Mock(),
            manual_api_reload_button=Mock(), manual_api_status=Mock(),
        )
        window.settings.get_string.return_value = "INTELLIGENT"
        window.manual_api_key_entry.get_text.return_value = " candidate "
        window._update_manual_api_section = lambda: SetupWindow._update_manual_api_section(window)

        SetupWindow.on_manual_api_key_changed(window, window.manual_api_key_entry)

        window.manual_api_reload_button.set_sensitive.assert_called_once_with(True)
        window.manual_finish_button.set_sensitive.assert_called_once_with(False)

    def test_stale_and_closed_tariff_loads_do_not_update_setup(self):
        for closed, request in ((True, 2), (False, 1)):
            window = SimpleNamespace(
                _closed=closed, _load_generation=2, region_to_tariffs={},
                _update_region_dropdown=Mock(), manual_status=Mock(),
            )
            self.assertFalse(SetupWindow._apply_tariff_data(window, {"_A": ["stale"]}, request))
            self.assertFalse(SetupWindow._show_manual_error(window, "stale error", request))
            self.assertEqual(window.region_to_tariffs, {})
            window._update_region_dropdown.assert_not_called()
            window.manual_status.set_label.assert_not_called()

    def test_account_result_cannot_replace_choices_after_leaving_account_page(self):
        for closed in (False, True):
            window = SimpleNamespace(
                _closed=closed, stack=Mock(), account_status=Mock(), settings=Mock(),
                validate_button=Mock(),
            )
            window.stack.get_visible_child_name.return_value = "manual"
            self.assertFalse(SetupWindow._finish_account_validation(window, "A-EXAMPLE", "candidate", 0, "tariff", None))
            window.settings.set_string.assert_not_called()
            window.stack.set_visible_child_name.assert_not_called()
            self.assertEqual(window.validate_button.set_sensitive.call_count, int(not closed))

    @patch("src.ui.setup_window.save_api_key_async")
    def test_account_validation_saves_only_current_verified_details(self, save):
        window = SimpleNamespace(
            _closed=False, _credential_save_pending=False, _credential_revision=1,
            stack=Mock(), account_status=Mock(), account_entry=Mock(), api_key_entry=Mock(),
            validate_button=Mock(), back_button=Mock(), _apply_verified_account=Mock(),
            manual_api_key_entry=Mock(), _manual_key_changed_handler=object(),
        )
        window.stack.get_visible_child_name.return_value = "account"
        window.account_entry.get_text.return_value = "A-EXAMPLE"
        window.api_key_entry.get_text.return_value = "candidate"
        SetupWindow._finish_account_validation(window, "A-EXAMPLE", "candidate", 1, None, "Account check failed")
        SetupWindow._finish_account_validation(window, "A-EXAMPLE", "candidate", 0, "tariff", None)
        SetupWindow._finish_account_validation(window, "A-EXAMPLE", "earlier key", 1, "tariff", None)
        save.assert_not_called()

        SetupWindow._finish_account_validation(window, "A-EXAMPLE", "candidate", 1, "tariff", None)
        self.assertTrue(SetupWindow.on_close_request(window, None))
        key, finish = save.call_args.args
        self.assertEqual(key, "candidate")
        window._apply_verified_account.assert_not_called()
        finish(True)
        self.assertFalse(window._account_credential_save_pending)
        window._apply_verified_account.assert_called_once_with("A-EXAMPLE", "tariff")
        window.manual_api_key_entry.set_text.assert_called_once_with("candidate")

    @patch("src.ui.setup_window.save_api_key_async")
    def test_failed_keyring_write_remains_dirty(self, save):
        window = SimpleNamespace(
            _manual_api_key_dirty=True, _credential_save_pending=False,
            _credential_save_callbacks=[], _credential_revision=0,
            manual_api_key_entry=Mock(), _update_manual_api_section=Mock(),
        )
        window._finish_manual_credential_save = lambda saved: SetupWindow._finish_manual_credential_save(window, saved)
        window.manual_api_key_entry.get_text.return_value = "secret-key"
        callback = Mock()
        SetupWindow._save_manual_api_key_entry(window, callback)
        callback.assert_not_called()
        save.call_args.args[1](False)
        callback.assert_called_once_with(False)
        self.assertTrue(window._manual_api_key_dirty)
        self.assertFalse(window._credential_save_pending)

    def test_close_waits_for_save_then_retries_close(self):
        window = SimpleNamespace(location_portal=None, _account_credential_save_pending=False, _manual_api_key_dirty=True,
                                 _credential_save_pending=False, _save_manual_api_key_entry=Mock(),
                                 _close_after_credential_save=Mock())
        self.assertTrue(SetupWindow.on_close_request(window, None))
        window._save_manual_api_key_entry.assert_called_once_with(window._close_after_credential_save)


if __name__ == "__main__":
    unittest.main()
