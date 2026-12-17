import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
import logging
import threading

import requests
from gi.repository import Adw, GLib, Gtk

from ..octopus_api import OctopusApiError, load_tariff_catalogue
from ..price_logic import get_tariff_options, infer_tariff_type_from_code
from ..region_location import REGION_CODE_TO_NAME as SHARED_REGION_CODE_TO_NAME
from ..region_location import LocationPortal
from ..secrets_manager import get_api_key_async, save_api_key_async
from ..usage_history import get_account_data
from ..utils import CacheManager, weak_callback
from .preferences_window import PreferencesDialog, action_row, add_location_action, status_label

logger = logging.getLogger(__name__)


class SetupWindow(Adw.Window):
    TARIFF_TYPES = PreferencesDialog.TARIFF_TYPES
    TARIFF_TYPE_CODES = PreferencesDialog.TARIFF_TYPE_CODES
    TARIFF_CODE_TO_NAME = PreferencesDialog.TARIFF_CODE_TO_NAME
    REGION_CODE_TO_NAME = SHARED_REGION_CODE_TO_NAME

    def __init__(self, settings, parent, on_complete=None, **kwargs):
        super().__init__(**kwargs)
        self.set_title("Set Up Agile Rates")
        self.set_transient_for(parent)
        self.set_modal(True)
        self.set_default_size(560, 620)
        self.set_size_request(320, 320)

        self.settings = settings
        self.parent_window = parent
        self.on_complete = on_complete
        self._api_key_available = False
        self._account_key_dirty = False
        self._credentials_loading = False
        self._credentials_requested = False
        self._credential_save_pending = False
        self._credential_save_callbacks = []
        self._credential_revision = 0
        self._account_credential_save_pending = False
        self._closed = False
        self.cache_manager = CacheManager(initialize=False)
        self.all_regions = sorted(self.REGION_CODE_TO_NAME.values())
        self.region_to_tariffs = {}
        self._displayed_tariffs = []
        self._load_generation = 0
        self.location_portal = None
        self._manual_api_key_dirty = False

        self.setup_ui()
        self.connect("close-request", weak_callback(self.on_close_request))

    def setup_ui(self):
        root = Adw.ToolbarView.new()
        header = Adw.HeaderBar.new()
        self.back_button = Gtk.Button.new_from_icon_name("go-previous-symbolic")
        self.back_button.set_tooltip_text("Back")
        self.back_button.add_css_class("flat")
        self.back_button.connect("clicked", weak_callback(self.on_back_clicked))
        header.pack_start(self.back_button)
        root.add_top_bar(header)

        self.stack = Gtk.Stack.new()
        self.stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self.stack.connect("notify::visible-child-name", weak_callback(self.on_page_changed))
        root.set_content(self.stack)

        self.short_window = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-height: 500sp"))
        self.add_breakpoint(self.short_window)
        self.stack.add_named(self._build_welcome_page(), "welcome")
        self.stack.add_named(self._build_account_page(), "account")
        self.stack.add_named(self._build_manual_page(), "manual")
        self.stack.add_named(self._build_complete_page(), "complete")
        self.set_content(root)
        self.stack.set_visible_child_name("welcome")
        self.on_page_changed(self.stack, None)

    def _build_page(self, title, subtitle=None, *, centered=False):
        page = Gtk.ScrolledWindow.new()
        page.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        clamp = Adw.Clamp.new()
        page.set_child(clamp)
        if centered:
            clamp.set_valign(Gtk.Align.CENTER)
            clamp.set_maximum_size(460)
        box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        box.set_margin_top(24)
        box.set_margin_bottom(24)
        box.set_margin_start(24)
        box.set_margin_end(24)
        clamp.set_child(box)

        title_label = Gtk.Label.new(title)
        title_label.add_css_class("title-1")
        title_label.set_wrap(True)
        if centered:
            title_label.set_justify(Gtk.Justification.CENTER)
        else:
            title_label.set_xalign(0)
        box.append(title_label)

        if subtitle:
            subtitle_label = Gtk.Label.new(subtitle)
            subtitle_label.add_css_class("body")
            subtitle_label.add_css_class("dim-label")
            subtitle_label.set_wrap(True)
            if centered:
                subtitle_label.set_justify(Gtk.Justification.CENTER)
            else:
                subtitle_label.set_xalign(0)
            box.append(subtitle_label)

        return page, box

    def _build_welcome_page(self):
        page, box = self._build_page(
            "Set up your tariff",
            "Connect your Octopus account to find your tariff and see your usage and costs. "
            "For prices alone, choose your tariff manually.",
            centered=True,
        )
        box.prepend(self._build_setup_artwork())

        actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, halign=Gtk.Align.CENTER)
        box.append(actions)
        full_button = Gtk.Button.new_with_label("Connect Account")
        full_button.add_css_class("pill")
        full_button.add_css_class("suggested-action")
        full_button.connect("clicked", weak_callback(self._show_account_page))
        actions.append(full_button)

        manual_button = Gtk.Button.new_with_label("Choose Tariff Manually")
        manual_button.connect("clicked", weak_callback(self._show_manual_page))
        manual_button.add_css_class("pill")
        actions.append(manual_button)

        return page

    def _build_setup_artwork(self):
        return self._build_resource_artwork(
            "/com/nedrichards/octopusagile/assets/setup-tour-illustration.png",
            190,
        )

    def _build_complete_artwork(self):
        return self._build_resource_artwork(
            "/com/nedrichards/octopusagile/assets/setup-complete-illustration.png",
            180,
        )

    def _build_resource_artwork(self, resource_path, height):
        artwork = Gtk.Picture.new_for_resource(resource_path)
        artwork.set_hexpand(True)
        artwork.set_size_request(-1, height)
        artwork.set_content_fit(Gtk.ContentFit.CONTAIN)
        artwork.set_accessible_role(Gtk.AccessibleRole.PRESENTATION)
        self.short_window.add_setter(artwork, "visible", False)
        return artwork

    def _build_account_page(self):
        page, box = self._build_page(
            "Connect your account",
            "Agile Rates keeps your API key in your desktop password store and uses it only for Octopus requests.",
        )

        credentials = Adw.PreferencesGroup.new()
        credentials.set_title("Account Details")
        box.append(credentials)
        link = Gtk.LinkButton.new_with_label(
            "https://octopus.energy/dashboard/developer/", "Get API Key"
        )
        link.set_tooltip_text("Open the Octopus developer dashboard")
        credentials.set_header_suffix(link)

        self.api_key_entry = Adw.PasswordEntryRow.new()
        self.api_key_entry.set_title("API Key")
        self._account_key_changed_handler = self.api_key_entry.connect("changed", weak_callback(self._on_account_key_changed))
        credentials.add(self.api_key_entry)

        self.account_entry = Adw.EntryRow.new()
        self.account_entry.set_title("Account Number")
        self.account_entry.set_text(self.settings.get_string("octopus-account-number"))
        credentials.add(self.account_entry)

        detail_help = Gtk.Label.new("Find your account number on your Octopus bill or dashboard.")
        detail_help.set_xalign(0)
        detail_help.set_wrap(True)
        detail_help.add_css_class("dim-label")
        box.append(detail_help)

        self.account_status = status_label()
        box.append(self.account_status)

        button_box = Adw.WrapBox(child_spacing=8, line_spacing=8)
        button_box.set_halign(Gtk.Align.END)
        box.append(button_box)

        skip_button = Gtk.Button.new_with_label("Set Up Manually")
        skip_button.connect("clicked", weak_callback(self._show_manual_page))
        button_box.append(skip_button)

        self.validate_button = Gtk.Button.new_with_label("Check Account")
        self.validate_button.add_css_class("suggested-action")
        self.validate_button.connect("clicked", weak_callback(self.on_validate_account_clicked))
        button_box.append(self.validate_button)

        return page

    def _build_manual_page(self):
        page, box = self._build_page(
            "Choose your tariff",
            "Agile and Go work without an account. Intelligent Go requires an API key.",
        )

        group = Adw.PreferencesGroup.new()
        box.append(group)

        if self.settings.get_string("selected-tariff-type") == "DUAL":
            self.TARIFF_TYPES = [*self.TARIFF_TYPES, "Day/night (account)"]
        self.tariff_type_model = Gtk.StringList.new(self.TARIFF_TYPES)
        self.tariff_type_row = Adw.ComboRow.new()
        self.tariff_type_row.set_title("Tariff Type")
        self.tariff_type_row.set_model(self.tariff_type_model)
        current_type = self.settings.get_string("selected-tariff-type")
        current_type_name = self.TARIFF_CODE_TO_NAME.get(current_type, "Agile")
        if current_type_name in self.TARIFF_TYPES:
            self.tariff_type_row.set_selected(self.TARIFF_TYPES.index(current_type_name))
        self.tariff_type_row.connect("notify::selected", weak_callback(self.on_tariff_type_selected))
        group.add(self.tariff_type_row)

        self.region_model = Gtk.StringList.new(self.all_regions)
        self.region_row = Adw.ComboRow.new()
        self.region_row.set_title("Region")
        self.region_row.set_model(self.region_model)
        self.region_row.connect("notify::selected", weak_callback(self.on_region_selected))
        group.add(self.region_row)

        self.tariff_model = Gtk.StringList.new(["Loading..."])
        self.tariff_row = Adw.ComboRow.new()
        self.tariff_row.set_title("Tariff")
        self.tariff_row.set_model(self.tariff_model)
        self.tariff_handler_id = self.tariff_row.connect("notify::selected", weak_callback(self.on_tariff_selected))
        group.add(self.tariff_row)

        self.location_button, self.location_status = add_location_action(group, self.on_location_suggestion_clicked)

        self.manual_api_group = Adw.PreferencesGroup.new()
        self.manual_api_group.set_title("Intelligent Go")
        box.append(self.manual_api_group)
        manual_api_link = Gtk.LinkButton.new_with_label(
            "https://octopus.energy/dashboard/developer/", "Get API Key"
        )
        manual_api_link.set_tooltip_text("Open the Octopus developer dashboard")
        self.manual_api_group.set_header_suffix(manual_api_link)

        self.manual_api_key_entry = Adw.PasswordEntryRow.new()
        self.manual_api_key_entry.set_title("API Key")
        self._manual_key_changed_handler = self.manual_api_key_entry.connect("changed", weak_callback(self.on_manual_api_key_changed))
        self.manual_api_group.add(self.manual_api_key_entry)

        self.manual_api_reload_button = action_row(
            "Load Tariffs", "view-refresh-symbolic", self.on_manual_api_reload_clicked
        )
        self.manual_api_group.add(self.manual_api_reload_button)
        self.manual_api_group.add(action_row("Use Account Setup", "avatar-default-symbolic", self._show_account_page))
        self.manual_api_status = status_label()
        self.manual_api_status.set_margin_top(8)
        self.manual_api_group.add(self.manual_api_status)

        self.manual_status = status_label()
        box.append(self.manual_status)
        self.manual_finish_button = Gtk.Button.new_with_label("Continue")
        self.manual_finish_button.set_halign(Gtk.Align.END)
        self.manual_finish_button.add_css_class("suggested-action")
        self.manual_finish_button.connect("clicked", weak_callback(self.on_manual_finish_clicked))
        box.append(self.manual_finish_button)

        self._update_manual_api_section()
        return page

    def _build_complete_page(self):
        page, box = self._build_page("Setup complete", centered=True)
        box.prepend(self._build_complete_artwork())

        self.complete_summary = Gtk.Label.new("")
        self.complete_summary.set_justify(Gtk.Justification.CENTER)
        self.complete_summary.set_wrap(True)
        self.complete_summary.add_css_class("dim-label")
        box.append(self.complete_summary)

        self.complete_next_steps = Gtk.Label.new("")
        self.complete_next_steps.set_justify(Gtk.Justification.CENTER)
        self.complete_next_steps.set_wrap(True)
        box.append(self.complete_next_steps)

        self.finish_button = Gtk.Button.new_with_label("Get Started")
        self.finish_button.add_css_class("suggested-action")
        self.finish_button.add_css_class("pill")
        self.finish_button.set_halign(Gtk.Align.CENTER)
        self.finish_button.connect("clicked", weak_callback(self.on_finish_clicked))
        box.append(self.finish_button)
        return page

    def on_page_changed(self, stack, _pspec):
        self.back_button.set_visible(stack.get_visible_child_name() not in ("welcome", "complete"))

    def on_back_clicked(self, _button):
        self._cancel_location()
        self._load_generation += 1
        current = self.stack.get_visible_child_name()
        if current in ("account", "manual", "complete"):
            self.stack.set_visible_child_name("welcome")

    def on_tariff_type_selected(self, _row, _pspec):
        selected_display_name = self._get_selected_string(self.tariff_type_row)
        selected_type_code = self.TARIFF_TYPE_CODES.get(selected_display_name, "AGILE")
        previous_type_code = self.settings.get_string("selected-tariff-type")
        self.settings.set_string("selected-tariff-type", selected_type_code)
        if selected_type_code != previous_type_code:
            self.region_to_tariffs = {}
            self._displayed_tariffs = []
            self.settings.set_string("selected-tariff-code", "")
        self._update_manual_api_section()
        self.load_tariffs_and_regions()

    def on_region_selected(self, _row, _pspec):
        selected_region_name = self._get_selected_string(self.region_row)
        selected_region_code = None
        for code, name in self.REGION_CODE_TO_NAME.items():
            if name == selected_region_name:
                selected_region_code = code
                break
        if selected_region_code:
            self._cancel_location()
            self.settings.set_string("selected-region-code", selected_region_code)
        self._update_tariff_dropdown()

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
        self._update_tariff_dropdown()
        self.location_button.set_sensitive(True)
        self.location_status.set_label(f"Region detected: {region_name}")
        self.location_portal = None

    def _location_suggestion_failed(self, message):
        self.location_button.set_sensitive(True)
        self.location_status.set_label(message)
        self.location_portal = None

    def on_close_request(self, _window):
        if self._account_credential_save_pending:
            return True
        if self.location_portal is not None:
            self.location_portal.cancel()
            self.location_portal = None
        if self._credential_save_pending:
            return True
        self._closed = True
        if self.stack.get_visible_child_name() == "complete" and self.on_complete:
            self.on_complete()
        return False

    def on_tariff_selected(self, _row, _pspec):
        selected_index = self.tariff_row.get_selected()
        if 0 <= selected_index < len(self._displayed_tariffs):
            self.settings.set_string("selected-tariff-code", self._displayed_tariffs[selected_index]["code"])

    def _load_credentials(self):
        if not self._credentials_requested:
            self._credentials_requested = True
            self._credentials_loading = True
            get_api_key_async(weak_callback(self._apply_existing_api_key))

    def _show_account_page(self, _button):
        self.stack.set_visible_child_name("account")
        self._load_credentials()

    def _show_manual_page(self, _button):
        self.stack.set_visible_child_name("manual")
        self.load_tariffs_and_regions()

    def _on_account_key_changed(self, _entry):
        self._account_key_dirty = True

    def _apply_existing_api_key(self, api_key):
        self._credentials_loading = False
        if self._closed or self._credential_revision:
            return
        # A late lookup must not replace text the user has already entered.
        if not self._manual_api_key_dirty:
            self.manual_api_key_entry.handler_block(self._manual_key_changed_handler)
            self.manual_api_key_entry.set_text(api_key or "")
            self.manual_api_key_entry.handler_unblock(self._manual_key_changed_handler)
        if not self._account_key_dirty:
            self.api_key_entry.handler_block(self._account_key_changed_handler)
            self.api_key_entry.set_text(api_key or "")
            self.api_key_entry.handler_unblock(self._account_key_changed_handler)
        self._api_key_available = bool(api_key) and not self._manual_api_key_dirty
        self._update_manual_api_section()
        if self.stack.get_visible_child_name() == "manual" and self.settings.get_string("selected-tariff-type") == "INTELLIGENT":
            self.load_tariffs_and_regions()

    def on_manual_api_key_changed(self, entry):
        self._manual_api_key_dirty = True
        self._api_key_available = False
        self._load_generation = getattr(self, "_load_generation", 0) + 1
        if entry.get_text().strip():
            self.manual_api_status.set_label("Load Intelligent Go tariffs to check this key. Finish setup to save it.")
        else:
            self.manual_api_status.set_label("Enter an API key to load Intelligent Go tariffs.")
        self._update_manual_api_section()

    def _save_manual_api_key_entry(self, on_saved):
        self._credential_save_callbacks.append(on_saved)
        if self._credential_save_pending:
            return
        if not self._manual_api_key_dirty:
            self._finish_manual_credential_save(True)
            return
        self._credential_save_pending = True
        api_key = self.manual_api_key_entry.get_text().strip()

        def finished(saved):
            self._credential_save_pending = False
            if saved:
                self._credential_revision += 1
                self._api_key_available = bool(api_key)
                if api_key != self.manual_api_key_entry.get_text().strip():
                    callbacks = self._credential_save_callbacks
                    self._credential_save_callbacks = []
                    for callback in callbacks:
                        self._save_manual_api_key_entry(callback)
                    return
                self._manual_api_key_dirty = False
            self._update_manual_api_section()
            self._finish_manual_credential_save(saved)

        save_api_key_async(api_key, finished)

    def _finish_manual_credential_save(self, saved):
        callbacks = self._credential_save_callbacks
        self._credential_save_callbacks = []
        for callback in callbacks:
            callback(saved)

    def on_manual_api_reload_clicked(self, _button):
        self.load_tariffs_and_regions()

    def on_validate_account_clicked(self, _button):
        api_key = self.api_key_entry.get_text().strip()
        account_number = self.account_entry.get_text().strip()
        if not api_key or not account_number:
            self.account_status.set_label("Enter both your API key and account number.")
            return
        if self._credential_save_pending:
            self.account_status.set_label("Wait for the password store, then check your account again.")
            return

        self.validate_button.set_sensitive(False)
        self.account_status.set_label("Checking account and detecting tariff...")
        threading.Thread(
            target=self._validate_account,
            args=(account_number, api_key, self._credential_revision),
            daemon=True,
        ).start()

    def _validate_account(self, account_number, api_key, credential_revision):
        tariff_code = None
        error = None
        try:
            account_data = get_account_data(account_number, api_key=api_key)
            tariff_code = self._extract_active_tariff_code(account_data)
            if not tariff_code:
                error = "No active electricity tariff was found on this account."
        except OctopusApiError as e:
            error = f"{e} Check your API key and account number."
        except requests.exceptions.RequestException:
            error = "Network error while validating the account."
        except Exception:
            logger.exception("Unexpected account validation failure")
            error = "An unexpected error occurred while validating the account."
        GLib.idle_add(self._finish_account_validation, account_number, api_key, credential_revision, tariff_code, error)

    def _finish_account_validation(self, account_number, api_key, credential_revision, tariff_code, error):
        if self._closed:
            return False
        self.validate_button.set_sensitive(True)
        if (
            self.stack.get_visible_child_name() != "account"
            or self._credential_save_pending
            or self._credential_revision != credential_revision
            or self.account_entry.get_text().strip() != account_number
            or self.api_key_entry.get_text().strip() != api_key
        ):
            self.account_status.set_label("Run the account check again to use your current details.")
            return False
        if error:
            self.account_status.set_label(error)
            return False

        # Keep the checked account and key together while the keyring saves.
        self._account_credential_save_pending = True
        self.stack.set_sensitive(False)
        self.back_button.set_sensitive(False)
        self.account_status.set_label("Saving the verified API key...")

        def saved(success):
            self._account_credential_save_pending = False
            self.stack.set_sensitive(True)
            self.back_button.set_sensitive(True)
            if not success:
                self.account_status.set_label("Could not save the API key to the password store.")
                return
            self._credential_revision += 1
            self._api_key_available = True
            self.manual_api_key_entry.handler_block(self._manual_key_changed_handler)
            self.manual_api_key_entry.set_text(api_key)
            self.manual_api_key_entry.handler_unblock(self._manual_key_changed_handler)
            self._manual_api_key_dirty = False
            self._apply_verified_account(account_number, tariff_code)

        save_api_key_async(api_key, saved)
        return False

    def _apply_verified_account(self, account_number, tariff_code):
        inferred_region_code = f"_{tariff_code.split('-')[-1]}" if "-" in tariff_code else ""
        self._load_generation += 1
        self.settings.set_string("octopus-account-number", account_number.upper())
        self.settings.set_string("selected-tariff-code", tariff_code)
        if inferred_region_code in self.REGION_CODE_TO_NAME:
            self.settings.set_string("selected-region-code", inferred_region_code)
        self.settings.set_string("selected-tariff-type", infer_tariff_type_from_code(tariff_code))
        self.complete_summary.set_label(
            f"Detected tariff {tariff_code} from your account."
        )
        self.complete_next_steps.set_label(
            "Usage history and costs will refresh in the background."
        )
        self.settings.set_boolean("setup-completed", True)
        self.stack.set_visible_child_name("complete")

    def on_manual_finish_clicked(self, _button):
        if not self.settings.get_string("selected-tariff-code"):
            self.manual_status.set_label("Choose a tariff before continuing.")
            return
        if self.settings.get_string("selected-tariff-type") == "INTELLIGENT":
            if not self.manual_api_key_entry.get_text().strip():
                self.manual_status.set_label("Add an API key before using Intelligent Go.")
                return
            if not self._api_key_available:
                self.manual_status.set_label("Load Intelligent Go tariffs with this key before continuing.")
                return
            self.stack.set_sensitive(False)
            self.back_button.set_sensitive(False)
            self._save_manual_api_key_entry(self._finish_manual_setup_after_save)
        else:
            self._finish_manual_setup_after_save(True)

    def _finish_manual_setup_after_save(self, saved):
        self.stack.set_sensitive(True)
        self.back_button.set_sensitive(True)
        if not saved:
            self.manual_status.set_label("Could not save the API key to the password store.")
            return
        selected_tariff = self.settings.get_string("selected-tariff-code")
        if not selected_tariff:
            self.manual_status.set_label("Choose a tariff before continuing.")
            return

        if self.settings.get_string("selected-tariff-type") == "INTELLIGENT" and not self.manual_api_key_entry.get_text().strip():
            self.manual_status.set_label("Add your API key before using Intelligent Go.")
            return
        if (
            self.settings.get_string("selected-tariff-type") == "INTELLIGENT"
            and infer_tariff_type_from_code(selected_tariff) != "INTELLIGENT"
        ):
            self.manual_status.set_label("Load and choose an Intelligent Go tariff before continuing.")
            return

        self.settings.set_boolean("setup-completed", True)
        self.complete_summary.set_label(
            "Your tariff is selected."
        )
        if self.settings.get_string("selected-tariff-type") == "INTELLIGENT":
            self.complete_next_steps.set_label(
                "Your API key is saved. Add your account number in Preferences to see usage history."
            )
        else:
            self.complete_next_steps.set_label(
                "Add your API key and account number in Preferences to see usage history."
            )
        self.stack.set_visible_child_name("complete")

    def on_finish_clicked(self, _button):
        self.close()

    def load_tariffs_and_regions(self):
        self._load_generation += 1
        request_id = self._load_generation
        self._update_manual_api_section()
        if self.settings.get_string("selected-tariff-type") == "INTELLIGENT":
            self._load_credentials()
        if self.settings.get_string("selected-tariff-type") == "INTELLIGENT" and self._credentials_loading:
            self.manual_status.set_label("Loading saved credentials...")
            return
        if self.settings.get_string("selected-tariff-type") == "INTELLIGENT" and not self.manual_api_key_entry.get_text().strip():
            self.region_to_tariffs = {}
            self._displayed_tariffs = []
            self.tariff_model = Gtk.StringList.new(["API key required"])
            self.tariff_row.set_model(self.tariff_model)
            self.tariff_row.set_sensitive(False)
            self.manual_finish_button.set_sensitive(False)
            self.manual_status.set_label("")
            if hasattr(self, "manual_api_status"):
                self.manual_api_status.set_label("Enter an API key, then load Intelligent Go tariffs.")
            return
        self.tariff_row.set_sensitive(False)
        self.manual_status.set_label("Fetching available tariffs...")
        tariff_type = self.settings.get_string("selected-tariff-type")
        candidate = self.manual_api_key_entry.get_text().strip() if tariff_type == "INTELLIGENT" else None
        thread = threading.Thread(target=self._fetch_tariffs, args=(request_id, tariff_type, candidate))
        thread.daemon = True
        thread.start()

    def _fetch_tariffs(self, request_id, tariff_type, candidate):
        try:
            catalogue = load_tariff_catalogue(self.cache_manager, tariff_type, self.REGION_CODE_TO_NAME, candidate)
            GLib.idle_add(self._apply_tariff_data, catalogue, request_id)
        except OctopusApiError as e:
            GLib.idle_add(self._show_manual_error, f"{e} Cannot load tariffs.", request_id)
        except requests.exceptions.RequestException:
            GLib.idle_add(self._show_manual_error, "Network error. Cannot load tariffs.", request_id)
        except Exception:
            logger.exception("Unexpected tariff loading failure")
            GLib.idle_add(self._show_manual_error, "An unexpected error occurred while loading tariffs.", request_id)

    def _apply_tariff_data(self, region_to_tariffs, request_id):
        if self._closed or request_id != self._load_generation:
            return False
        self.region_to_tariffs = region_to_tariffs
        self._update_region_dropdown()
        self._update_tariff_dropdown()
        self.manual_status.set_label("")
        if self.settings.get_string("selected-tariff-type") == "INTELLIGENT":
            self._api_key_available = True
            self.manual_api_status.set_label("Intelligent Go tariffs loaded. Choose your region and tariff.")
        self._update_manual_api_section()
        return False

    def _show_manual_error(self, message, request_id):
        if self._closed or request_id != self._load_generation:
            return False
        self.manual_status.set_label(message)
        self.tariff_row.set_sensitive(False)
        self._update_manual_api_section()
        return False

    def _update_region_dropdown(self):
        selected_region_code = self.settings.get_string("selected-region-code")
        selected_region_name = self.REGION_CODE_TO_NAME.get(selected_region_code)
        if not selected_region_name:
            saved_tariff = self.settings.get_string("selected-tariff-code")
            inferred_region = f"_{saved_tariff.rsplit('-', 1)[-1]}"
            selected_region_code = inferred_region if inferred_region in self.REGION_CODE_TO_NAME else "_A"
            selected_region_name = self.REGION_CODE_TO_NAME[selected_region_code]
            self.settings.set_string("selected-region-code", selected_region_code)

        if selected_region_name in self.all_regions:
            self.region_row.set_selected(self.all_regions.index(selected_region_name))

    def _update_tariff_dropdown(self):
        selected_region_code = self.settings.get_string("selected-region-code")
        tariffs, selected_index = get_tariff_options(
            self.region_to_tariffs, selected_region_code,
            self.settings.get_string("selected-tariff-type"), self.settings.get_string("selected-tariff-code"),
        )
        self._displayed_tariffs = tariffs
        if not tariffs:
            self.settings.set_string("selected-tariff-code", "")
            self.tariff_model = Gtk.StringList.new(["No tariffs available"])
            self.tariff_row.set_model(self.tariff_model)
            self.tariff_row.set_sensitive(False)
            self._update_manual_api_section()
            return

        with self.tariff_row.handler_block(self.tariff_handler_id):
            self.tariff_model = Gtk.StringList.new([tariff["full_name"] for tariff in tariffs])
            self.tariff_row.set_model(self.tariff_model)
            self.tariff_row.set_selected(selected_index)
        self.settings.set_string("selected-tariff-code", tariffs[selected_index]["code"])
        self.tariff_row.set_sensitive(True)
        self._update_manual_api_section()

    def _update_manual_api_section(self):
        if not hasattr(self, "manual_api_group"):
            return

        is_intelligent = self.settings.get_string("selected-tariff-type") == "INTELLIGENT"
        self.manual_api_group.set_visible(is_intelligent)
        if not hasattr(self, "manual_finish_button"):
            return

        if not is_intelligent:
            self.manual_finish_button.set_sensitive(bool(self.settings.get_string("selected-tariff-code")))
            return

        has_key = bool(self.manual_api_key_entry.get_text().strip())
        self.manual_api_reload_button.set_sensitive(has_key)
        self.manual_finish_button.set_sensitive(self._api_key_available and has_key and bool(self.settings.get_string("selected-tariff-code")))
        if not has_key and not self.manual_api_status.get_label():
            self.manual_api_status.set_label("Enter an API key to load Intelligent Go tariffs.")

    def _extract_active_tariff_code(self, account_data):
        return PreferencesDialog._extract_active_tariff_code(self, account_data)

    def _get_selected_string(self, combo_row):
        selected = combo_row.get_selected_item()
        return selected.get_string() if selected else None
