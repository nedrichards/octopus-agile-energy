import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
import logging
import threading
from datetime import UTC, datetime
from typing import ClassVar

import requests
from gi.repository import Adw, GLib, Gtk

from ..octopus_api import OctopusApiError, load_tariff_catalogue
from ..price_logic import get_tariff_options, infer_tariff_type_from_code
from ..region_location import (
    REGION_CODE_TO_NAME as SHARED_REGION_CODE_TO_NAME,
)
from ..region_location import (
    REGION_NAME_TO_CODE as SHARED_REGION_NAME_TO_CODE,
)
from ..region_location import (
    LocationPortal,
)
from ..secrets_manager import get_api_key_async, save_api_key_async
from ..usage_history import (
    ACCOUNT_NUMBER_PATTERN,
    get_account_data,
)
from ..utils import CacheManager, weak_callback

logger = logging.getLogger(__name__)


class PreferencesDialog(Adw.PreferencesDialog):
    TARIFF_TYPES: ClassVar[list[str]] = ["Agile", "Go", "Intelligent Go"]
    TARIFF_TYPE_CODES: ClassVar[dict[str, str]] = {
        "Agile": "AGILE",
        "Go": "GO",
        "Intelligent Go": "INTELLIGENT",
        "Day/night (account)": "DUAL",
    }
    TARIFF_CODE_TO_NAME: ClassVar[dict[str, str]] = {v: k for k, v in TARIFF_TYPE_CODES.items()}
    REGION_CODE_TO_NAME: ClassVar[dict[str, str]] = SHARED_REGION_CODE_TO_NAME
    REGION_NAME_TO_CODE: ClassVar[dict[str, str]] = SHARED_REGION_NAME_TO_CODE

    def __init__(self, settings, refresh_usage=None, **kwargs):
        super().__init__(**kwargs)
        self.set_title("Preferences")

        self.settings = settings
        self.refresh_usage = refresh_usage
        self._credential_revision = 0
        self._usage_revision = 0
        self._closed = False
        self.cache_manager = CacheManager(initialize=False)
        # self.all_regions now stores full names for display in dropdown
        self.all_regions = sorted(self.REGION_CODE_TO_NAME.values())
        self.region_to_tariffs = {}  # To be populated by API data for these regions
        self._displayed_tariffs = []
        self._load_generation = 0
        self._auto_detect_generation = 0
        self.location_portal = None
        self._api_key_dirty = False
        self._credential_save_pending = False
        self._credential_save_callbacks = []

        self.setup_ui()
        get_api_key_async(weak_callback(self._apply_existing_api_key))
        self.load_tariffs_and_regions()  # Initiate loading of tariff data

        self.connect("closed", weak_callback(self.on_closed))

    def setup_ui(self):
        page = Adw.PreferencesPage.new()
        page.set_margin_top(28)
        page.set_margin_bottom(18)
        self.add(page)

        group = Adw.PreferencesGroup.new()
        group.set_title("Your Tariff")
        group.set_description("Configure your tariff and region.")
        page.add(group)

        # Tariff Type selection
        if self.settings.get_string("selected-tariff-type") == "DUAL":
            self.TARIFF_TYPES = [*self.TARIFF_TYPES, "Day/night (account)"]
        self.tariff_type_model = Gtk.StringList.new(self.TARIFF_TYPES)
        self.tariff_type_row = Adw.ComboRow.new()
        self.tariff_type_row.set_title("Tariff Type")
        self.tariff_type_row.set_model(self.tariff_type_model)
        group.add(self.tariff_type_row)

        # Set initial selected type
        current_type = self.settings.get_string("selected-tariff-type")
        current_type_name = self.TARIFF_CODE_TO_NAME.get(current_type, "Agile")
        if current_type_name in self.TARIFF_TYPES:
            self.tariff_type_row.set_selected(self.TARIFF_TYPES.index(current_type_name))

        self.tariff_type_handler_id = self.tariff_type_row.connect("notify::selected", weak_callback(self.on_tariff_type_selected))

        # Region selection
        self.region_model = Gtk.StringList.new(self.all_regions)
        self.region_row = Adw.ComboRow.new()
        self.region_row.set_title("Region")
        self.region_row.set_model(self.region_model)
        group.add(self.region_row)
        self.region_handler_id = self.region_row.connect("notify::selected", weak_callback(self.on_region_selected))

        self.location_button = Gtk.Button.new_with_label("Use my location")
        self.location_button.set_margin_top(12)
        self.location_button.set_tooltip_text("Find my electricity region")
        self.location_button.connect("clicked", weak_callback(self.on_location_suggestion_clicked))
        group.add(self.location_button)

        self.location_status = Gtk.Label.new(
            "Uses your device location to find your electricity region. It is processed locally and is not stored."
        )
        self.location_status.set_xalign(0)
        self.location_status.set_wrap(True)
        self.location_status.set_margin_top(12)
        self.location_status.set_margin_bottom(12)
        self.location_status.add_css_class("dim-label")
        self.location_status.set_accessible_role(Gtk.AccessibleRole.STATUS)
        group.add(self.location_status)

        # Tariff selection
        self.tariff_model = Gtk.StringList.new(["Loading..."])
        self.tariff_row = Adw.ComboRow.new()
        self.tariff_row.set_title("Tariff")
        self.tariff_row.set_model(self.tariff_model)
        group.add(self.tariff_row)
        self.tariff_handler_id = self.tariff_row.connect("notify::selected", weak_callback(self.on_tariff_selected))

        # API Key Section
        api_group = Adw.PreferencesGroup.new()
        api_group.set_title("API Authentication (Optional)")
        api_group.set_description("Required for Intelligent Go rates and account features.")
        page.add(api_group)

        self.api_key_entry = Adw.PasswordEntryRow.new()
        self.api_key_entry.set_title("API Key")

        self._key_changed_handler = self.api_key_entry.connect("changed", weak_callback(self.on_api_key_changed))
        api_group.add(self.api_key_entry)

        self.account_number_row = Adw.EntryRow.new()
        self.account_number_row.set_title("Account number")
        self.account_number_row.set_tooltip_text("Used for account features (e.g. A-12345678)")
        self.account_number_entry = self.account_number_row
        self.account_number_entry.set_text(self.settings.get_string("octopus-account-number"))
        self.account_number_entry.connect("changed", weak_callback(self.on_account_number_changed))
        api_group.add(self.account_number_row)

        self.auto_detect_button = Gtk.Button.new_with_label("Auto-detect tariff from account")
        self.auto_detect_button.set_margin_top(12)
        self.auto_detect_button.set_margin_bottom(4)
        self.auto_detect_button.connect("clicked", weak_callback(self.on_auto_detect_clicked))
        api_group.add(self.auto_detect_button)

        self.auto_detect_status = Gtk.Label.new("")
        self.auto_detect_status.set_xalign(0)
        self.auto_detect_status.add_css_class("dim-label")
        self.auto_detect_status.set_wrap(True)
        self.auto_detect_status.set_accessible_role(Gtk.AccessibleRole.STATUS)
        api_group.add(self.auto_detect_status)

        usage_group = Adw.PreferencesGroup.new()
        usage_group.set_title("Usage history")
        usage_group.set_description(
            "Refresh recent usage and recheck up to 14 days of older gaps. Repeat to check further gaps."
        )
        page.add(usage_group)

        self.refresh_usage_button = Gtk.Button.new_with_label("Recheck older usage history")
        self.refresh_usage_button.set_margin_top(12)
        self.refresh_usage_button.connect("clicked", weak_callback(self.on_refresh_usage_clicked))
        usage_group.add(self.refresh_usage_button)

        self.usage_status = Gtk.Label.new("")
        self.usage_status.set_xalign(0)
        self.usage_status.add_css_class("dim-label")
        self.usage_status.set_wrap(True)
        self.usage_status.set_accessible_role(Gtk.AccessibleRole.STATUS)
        usage_group.add(self.usage_status)

    def _apply_existing_api_key(self, api_key):
        if self._closed or self._credential_revision:
            return
        if api_key and not self._api_key_dirty:
            self.api_key_entry.handler_block(self._key_changed_handler)
            self.api_key_entry.set_text(api_key)
            self.api_key_entry.handler_unblock(self._key_changed_handler)

    def on_api_key_changed(self, entry):
        self._api_key_dirty = True
        self._set_auto_detect_status("API key changed. It will be saved before the next account action.")

    def _save_api_key_entry(self, on_saved):
        self._credential_save_callbacks.append(on_saved)
        if self._credential_save_pending:
            return
        if not self._api_key_dirty:
            self._finish_credential_save(True)
            return
        self._credential_save_pending = True
        text = self.api_key_entry.get_text().strip()

        def finished(saved):
            self._credential_save_pending = False
            if saved:
                self._credential_revision += 1
                if text != self.api_key_entry.get_text().strip():
                    callbacks = self._credential_save_callbacks
                    self._credential_save_callbacks = []
                    for callback in callbacks:
                        self._save_api_key_entry(callback)
                    return
                self._api_key_dirty = False
            self._finish_credential_save(saved)

        save_api_key_async(text, finished)

    def _finish_credential_save(self, saved):
        callbacks = self._credential_save_callbacks
        self._credential_save_callbacks = []
        for callback in callbacks:
            callback(saved)

    def when_credentials_saved(self, callback):
        if self._credential_save_pending:
            self._credential_save_callbacks.append(callback)
        else:
            callback(not self._api_key_dirty)

    def on_tariff_type_selected(self, dropdown, pspec):
        selected_display_name = self._get_selected_string(self.tariff_type_row)
        selected_type_code = self.TARIFF_TYPE_CODES.get(selected_display_name, "AGILE")
        self._load_generation += 1
        request_id = self._load_generation
        self.region_to_tariffs = {}
        self._displayed_tariffs = []
        self.tariff_row.set_sensitive(False)
        if selected_type_code != self.settings.get_string("selected-tariff-type"):
            self.settings.set_string("selected-tariff-code", "")
        self.settings.set_string("selected-tariff-type", selected_type_code)

        def saved(success):
            if not self._is_current_load(request_id):
                return
            if not success and selected_type_code == "INTELLIGENT":
                self._set_auto_detect_status("Could not save the API key to the password store.")
                return
            self.load_tariffs_and_regions()

        self._save_api_key_entry(saved)

    def on_account_number_changed(self, entry):
        self.settings.set_string("octopus-account-number", entry.get_text().strip().upper())

    def on_auto_detect_clicked(self, _button):
        self.auto_detect_button.set_sensitive(False)
        self._save_api_key_entry(self._start_auto_detect_after_save)

    def _start_auto_detect_after_save(self, saved):
        if not saved or self._closed:
            self.auto_detect_button.set_sensitive(True)
            if not saved:
                self._set_auto_detect_status("Could not save the API key to the password store.")
            return
        self._set_auto_detect_status("Detecting tariff from account...")
        self._auto_detect_generation += 1
        threading.Thread(target=self._auto_detect_from_account,
                         args=(self._auto_detect_generation, self._auto_detect_context()), daemon=True).start()

    def _auto_detect_context(self):
        return tuple(self.settings.get_string(key).strip() for key in (
            "octopus-account-number", "selected-tariff-code", "selected-region-code", "selected-tariff-type",
        )) + (self._credential_revision, self.api_key_entry.get_text())

    def _set_auto_detect_button_state(self, sensitive):
        self.auto_detect_button.set_sensitive(sensitive)
        return False

    def _set_auto_detect_status(self, message):
        self.auto_detect_status.set_label(message)
        return False

    def on_refresh_usage_clicked(self, _button):
        self.refresh_usage_button.set_sensitive(False)
        self._save_api_key_entry(self._start_usage_refresh_after_save)

    def _start_usage_refresh_after_save(self, saved):
        if not saved or self._closed:
            self.refresh_usage_button.set_sensitive(True)
            if not saved:
                self._set_usage_status("Could not save the API key to the password store.")
            return
        self._set_usage_status("Refreshing usage history...")
        account_number = self.settings.get_string("octopus-account-number").strip()
        if not ACCOUNT_NUMBER_PATTERN.fullmatch(account_number):
            self._set_usage_status("Enter a valid account number first.")
            self._set_refresh_usage_button_state(True)
            return
        self.refresh_usage(self, account_number)

    def _set_usage_status(self, message):
        self.usage_status.set_label(message)
        return False

    def _set_refresh_usage_button_state(self, sensitive):
        self.refresh_usage_button.set_sensitive(sensitive)
        return False

    def _auto_detect_from_account(self, request_id, context):
        result = None
        error = None
        try:
            account_number = context[0]
            if not account_number:
                error = "Add your account number, then try auto-detect again."
            else:
                account_data = get_account_data(account_number)
                tariff_code = self._extract_active_tariff_code(account_data)
                if tariff_code:
                    result = (tariff_code, f"_{tariff_code.split('-')[-1]}" if "-" in tariff_code else "",
                              infer_tariff_type_from_code(tariff_code))
                else:
                    error = "No active electricity tariff agreement found on this account."
        except OctopusApiError:
            error = "Auto-detect failed. Check API key/account number and try again."
        except requests.exceptions.RequestException:
            error = "Network error while auto-detecting tariff. Please retry."
        except Exception:
            logger.exception("Unexpected tariff auto-detection failure")
            error = "Unexpected error while auto-detecting tariff."
        GLib.idle_add(self._finish_auto_detect, request_id, context, result, error)

    def _finish_auto_detect(self, request_id, context, result, error):
        if self._closed or request_id != self._auto_detect_generation:
            return False
        if context != self._auto_detect_context():
            self._set_auto_detect_status("Settings changed. Run auto-detect again to use your current choices.")
        elif result:
            return self._apply_auto_detected_tariff(*result)
        else:
            self._set_auto_detect_status(error)
        self._set_auto_detect_button_state(True)
        return False

    def _apply_auto_detected_tariff(self, tariff_code, inferred_region_code, inferred_tariff_type):
        if self._closed:
            return False
        self._cancel_location()
        self.settings.set_string("selected-tariff-code", tariff_code)
        if inferred_region_code in self.REGION_CODE_TO_NAME:
            self.settings.set_string("selected-region-code", inferred_region_code)
        self.settings.set_string("selected-tariff-type", inferred_tariff_type)
        if inferred_tariff_type == "DUAL" and "Day/night (account)" not in self.TARIFF_TYPES:
            self.TARIFF_TYPES = [*self.TARIFF_TYPES, "Day/night (account)"]
            self.tariff_type_model.append("Day/night (account)")
        self._sync_tariff_type_selection()
        self.load_tariffs_and_regions()
        self._set_auto_detect_status("Auto-detect complete. Tariff settings were updated.")
        self._set_auto_detect_button_state(True)
        return False

    def _extract_active_tariff_code(self, account_data):
        now = datetime.now(UTC)

        for property_data in account_data.get("properties", []):
            for meter_point in property_data.get("electricity_meter_points", []):
                for agreement in meter_point.get("agreements", []):
                    valid_from = agreement.get("valid_from")
                    valid_to = agreement.get("valid_to")
                    tariff_code = agreement.get("tariff_code")

                    if (not tariff_code or not valid_from or not tariff_code.startswith(("E-1R-", "E-2R-"))
                            or not infer_tariff_type_from_code(tariff_code)
                            or f"_{tariff_code.split('-')[-1]}" not in self.REGION_CODE_TO_NAME):
                        continue

                    try:
                        start = datetime.fromisoformat(valid_from)
                        end = datetime.fromisoformat(valid_to) if valid_to else None
                    except (ValueError, TypeError):
                        continue
                    if not start.tzinfo or (end and not end.tzinfo):
                        continue

                    if start <= now and (end is None or now < end):
                        return tariff_code

        return None

    def load_tariffs_and_regions(self):
        """
        Fetches available Octopus tariffs in a separate thread.
        """
        self._load_generation += 1
        request_id = self._load_generation
        tariff_type = self.settings.get_string("selected-tariff-type")
        self.region_row.set_sensitive(True)
        self.tariff_row.set_sensitive(False)
        self.region_row.set_subtitle("Select your region.")
        self.tariff_row.set_subtitle("Fetching tariffs...")

        thread = threading.Thread(target=self._fetch_agile_tariffs, args=(request_id, tariff_type))
        thread.daemon = True
        thread.start()

    def _is_current_load(self, request_id):
        return not self._closed and request_id == self._load_generation

    def _apply_tariff_data(self, region_to_tariffs_map, request_id):
        if not self._is_current_load(request_id):
            return False

        self.region_to_tariffs = region_to_tariffs_map
        self._update_dropdowns_ui()
        return False

    def _show_load_error_if_current(self, message, request_id):
        if not self._is_current_load(request_id):
            return False

        self._show_load_error(message)
        return False

    def _fetch_agile_tariffs(self, request_id, tariff_type):
        """
        Fetches the latest tariff data from the Octopus API based on the selected type.
        """
        try:
            catalogue = load_tariff_catalogue(self.cache_manager, tariff_type, self.REGION_CODE_TO_NAME)
            GLib.idle_add(self._apply_tariff_data, catalogue, request_id)
        except OctopusApiError as e:
            GLib.idle_add(self._show_load_error_if_current, f"{e} Cannot load tariffs.", request_id)
        except requests.exceptions.RequestException:
            GLib.idle_add(self._show_load_error_if_current, "Network error. Cannot load tariffs.", request_id)
        except Exception:
            logger.exception("Unexpected tariff loading failure")
            GLib.idle_add(self._show_load_error_if_current, "An unexpected error occurred.", request_id)

    def _update_dropdowns_ui(self):
        """
        Updates the UI dropdowns with the fetched regions and tariffs.
        This must run on the main GTK thread.
        """
        self._sync_tariff_type_selection()
        self.region_row.handler_block(self.region_handler_id)

        self.region_row.set_sensitive(True)
        self.region_row.set_subtitle("Select your region to see available tariffs.")

        selected_region_code = self.settings.get_string("selected-region-code")
        saved_tariff_code = self.settings.get_string("selected-tariff-code")
        selected_display_name = None

        if selected_region_code and selected_region_code in self.REGION_CODE_TO_NAME:
            selected_display_name = self.REGION_CODE_TO_NAME[selected_region_code]
        elif saved_tariff_code:
            inferred_region_code = f"_{saved_tariff_code.split('-')[-1]}" if "-" in saved_tariff_code else ""
            if inferred_region_code in self.REGION_CODE_TO_NAME:
                selected_display_name = self.REGION_CODE_TO_NAME[inferred_region_code]
                self.settings.set_string("selected-region-code", inferred_region_code)
        else:
            default_region_code = '_A'
            selected_display_name = self.REGION_CODE_TO_NAME.get(default_region_code, self.all_regions[0] if self.all_regions else None)
            if selected_display_name and selected_region_code != default_region_code:
                self.settings.set_string("selected-region-code", default_region_code)

        if selected_display_name and selected_display_name in self.all_regions:
            index = self.all_regions.index(selected_display_name)
            self.region_row.set_selected(index)
        elif self.all_regions:
            self.region_row.set_selected(0)
            self.settings.set_string("selected-region-code", self.REGION_NAME_TO_CODE[self.all_regions[0]])
        else:
            self.region_row.set_subtitle("No regions found.")
            self.region_row.set_sensitive(False)

        self._update_tariff_dropdown_for_region()

        self.region_row.handler_unblock(self.region_handler_id)

    def _sync_tariff_type_selection(self):
        tariff_type = self.settings.get_string("selected-tariff-type")
        display_name = self.TARIFF_CODE_TO_NAME.get(tariff_type)
        if display_name:
            with self.tariff_type_row.handler_block(self.tariff_type_handler_id):
                self.tariff_type_row.set_selected(self.TARIFF_TYPES.index(display_name))

    def on_region_selected(self, dropdown, pspec):
        """
        Callback when a new region is selected. Updates the tariff dropdown and saves the setting.
        """
        selected_display_name = self._get_selected_string(self.region_row)
        selected_region_code = self.REGION_NAME_TO_CODE.get(selected_display_name, "")
        self._cancel_location()
        self.settings.set_string("selected-region-code", selected_region_code)
        self._update_tariff_dropdown_for_region()

    def _cancel_location(self):
        if self.location_portal is not None:
            self.location_portal.cancel()
            self.location_portal = None
            self.location_button.set_sensitive(True)
            self.location_status.set_label("")

    def on_location_suggestion_clicked(self, _button):
        self.location_button.set_sensitive(False)
        self.location_status.set_label("Finding your region…")
        self.location_portal = LocationPortal(self._apply_location_suggestion, self._location_suggestion_failed)
        self.location_portal.start()

    def _apply_location_suggestion(self, region_code):
        self.location_portal = None
        region_name = self.REGION_CODE_TO_NAME.get(region_code)
        if not region_name:
            self._location_suggestion_failed("The location did not match a known electricity region.")
            return
        self.settings.set_string("selected-region-code", region_code)
        if region_name in self.all_regions:
            self.region_row.set_selected(self.all_regions.index(region_name))
        self._update_tariff_dropdown_for_region()
        self.location_button.set_sensitive(True)
        self.location_status.set_label(f"Region detected: {region_name}")
        self.location_portal = None

    def _location_suggestion_failed(self, message):
        self.location_button.set_sensitive(True)
        self.location_status.set_label(message)
        self.location_portal = None

    def on_tariff_selected(self, dropdown, pspec):
        """Save a tariff selected from the displayed choices."""
        selected_index = self.tariff_row.get_selected()
        if 0 <= selected_index < len(self._displayed_tariffs):
            self.settings.set_string("selected-tariff-code", self._displayed_tariffs[selected_index]["code"])

    def _update_tariff_dropdown_for_region(self):
        """
        Updates the tariff dropdown based on the currently selected region.
        """
        selected_display_name = self._get_selected_string(self.region_row)
        selected_region_code = self.REGION_NAME_TO_CODE.get(selected_display_name, None)

        tariffs, selected_index = get_tariff_options(
            self.region_to_tariffs, selected_region_code,
            self.settings.get_string("selected-tariff-type"), self.settings.get_string("selected-tariff-code"),
        )
        self._displayed_tariffs = tariffs
        with self.tariff_row.handler_block(self.tariff_handler_id):
            if not tariffs:
                self.settings.set_string("selected-tariff-code", "")
                self.tariff_row.set_model(Gtk.StringList.new(["No Tariffs Available"]))
                self.tariff_row.set_sensitive(False)
                self.tariff_row.set_subtitle("No region selected or no tariffs found.")
                return

            self.tariff_row.set_model(Gtk.StringList.new([tariff["full_name"] for tariff in tariffs]))
            self.tariff_row.set_selected(selected_index)
            self.tariff_row.set_sensitive(True)
            self.tariff_row.set_subtitle("Select your tariff from the list.")
        self.settings.set_string("selected-tariff-code", tariffs[selected_index]["code"])

    def _show_load_error(self, message):
        """Displays an error message in the preferences window if loading fails."""
        self.region_row.set_subtitle(message)
        self.tariff_row.set_subtitle(message)
        self.region_row.set_sensitive(False)
        self.tariff_row.set_sensitive(False)

    def _get_selected_string(self, combo_row):
        item = combo_row.get_selected_item()
        return item.get_string() if item else ""

    def on_closed(self, _dialog):
        """Save pending changes and cancel dialog work after closing."""
        self._closed = True
        self._load_generation = getattr(self, "_load_generation", 0) + 1
        self._auto_detect_generation = getattr(self, "_auto_detect_generation", 0) + 1
        self._cancel_location()
        account = self.settings.get_string("octopus-account-number").strip()
        if not account or ACCOUNT_NUMBER_PATTERN.fullmatch(account):
            self._save_api_key_entry(lambda _saved: None)
