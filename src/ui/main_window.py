import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
import logging
import math
import os
import threading
import time
from datetime import UTC, datetime, timedelta

import cairo
import requests
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from ..find_cheapest_presentation import (
    build_find_cheapest_presentation,
    build_fixed_start_presentation,
)
from ..markup import markup
from ..octopus_api import OctopusApiError, account_refresh, fetch_pages
from ..price_bands import PRICE_BAND_NEGATIVE, PRICE_BAND_VERSION, get_price_band
from ..price_cache import (
    PRICE_RETRY_DELAYS_SECONDS,
    build_rates_cache_key,
    get_price_request_period,
    is_rates_cache_stale,
    next_price_release_check,
    rates_cover_expected_horizon,
)
from ..price_formatting import format_gbp, format_unit_price_gbp
from ..price_logic import (
    build_dual_register_price_windows,
    build_fixed_start_price_window,
    current_rate_record,
    extract_product_code,
    infer_tariff_type_from_code,
    normalize_forecast,
    ordered_prices,
)
from ..price_logic import find_cheapest_slot as calculate_cheapest_slot
from ..price_logic import find_cheapest_timer_slot as calculate_cheapest_timer_slot
from ..secrets_manager import get_api_key
from ..uk_time import UK_TIMEZONE, expected_half_hours_for_local_day, is_complete_usage_day
from ..usage_history import (
    ACCOUNT_NUMBER_PATTERN,
    USAGE_CACHE_VERSION,
    get_account_data,
    refresh_history,
    validated_usage_cache,
)
from ..usage_insights import build_usage_dashboard_data
from ..usage_presentation import (
    add_usage_cost_insights,
    get_complete_daily_costs,
    get_usage_chart_series,
)
from ..utils import CacheManager
from .adaptive_layout import (
    DEFAULT_CHART_SLOTS,
    PLAN_COLUMN_SPACING,
    PLAN_PANE_WIDTH,
    USAGE_COLUMN_SPACING,
    USAGE_DETAILS_COLUMN_SPACING,
    get_chart_content_width,
    get_chart_height,
    get_chart_scroll_value,
    get_chart_slot_count,
    get_content_margin,
    get_plan_chart_width,
    get_price_summary_mode,
    get_time_label_interval,
    get_usage_chart_content_width,
    get_usage_chart_width,
    get_usage_details_max_width,
    get_usage_top_row_height,
    is_compact_width,
    is_plan_wide_layout,
    is_usage_details_wide_layout,
    is_usage_wide_layout,
)
from .custom_spin_button import CustomSpinButton
from .paid_rate_chart import PaidRateChart
from .preferences_window import PreferencesDialog
from .price_chart import PriceChartWidget
from .setup_window import SetupWindow

logger = logging.getLogger(__name__)
USAGE_BACKGROUND_REFRESH_INTERVAL_SECONDS = 6 * 60 * 60
USAGE_RETRY_INTERVAL_SECONDS = 5 * 60
SUBTLE_ANIMATION_DURATION_MS = 180
MAIN_VIEW_NAMES = frozenset(("prices", "plan", "usage"))


class MainWindow(Adw.ApplicationWindow):
    """
    The main application window, inheriting from Adw.ApplicationWindow for LibAdwaita styling.
    Manages UI setup, data fetching, and display updates.
    """
    def __init__(self, initial_main_view=None, **kwargs):
        super().__init__(**kwargs)

        self._initial_main_view = (
            initial_main_view if initial_main_view in MAIN_VIEW_NAMES else None
        )
        self._suppress_main_view_save = False

        self._signal_handlers = []
        self._draw_areas = []
        self._owned_actions = []
        self.settings = Gio.Settings.new("com.nedrichards.octopusagile")
        if self.settings.get_string("selected-tariff-code").startswith("E-2R-"):
            self.settings.set_string("selected-tariff-type", "DUAL")
        self._price_identity = self._configured_tariff()
        self._price_blocked = False
        self._applying_settings = False
        self._plan_timer_id = None
        self._update_window_title()

        self.all_prices = []
        self.chart_prices = []
        self._chart_slot_capacity = None
        self.current_price_data = None
        self.cache_manager = CacheManager(initialize=False)
        self.usage_cache_manager = CacheManager(
            cache_dir_name="octopus-agile-usage",
            cache_expiry_days=450,
            initialize=False,
        )

        # Initialize Gio.Settings
        self._connect_signal(self.settings, "changed::selected-tariff-type", self.on_setting_changed)
        self._connect_signal(self.settings, "changed::selected-tariff-code", self.on_setting_changed)
        self._connect_signal(self.settings, "changed::selected-region-code", self.on_setting_changed)
        self._connect_signal(self.settings, "changed::octopus-account-number", self.on_usage_account_changed)

        self.settings.bind("window-width", self, "default-width", Gio.SettingsBindFlags.DEFAULT)
        self.settings.bind("window-height", self, "default-height", Gio.SettingsBindFlags.DEFAULT)
        self.settings.bind("window-maximized", self, "maximized", Gio.SettingsBindFlags.DEFAULT)

        self.preferences_window = None
        self.setup_window = None
        self.best_slot_start_time = None
        self.best_slot_end_time = None
        self.best_slot_average_price = None
        self.plan_comparison_start_time = None
        self._fetch_generation = 0
        self.price_refresh_in_progress = False
        self._price_refresh_queued = False
        self._queued_price_refresh_force = False
        self._price_synced_at = None
        self._next_price_refresh_at = None
        self._price_retry_attempt = 0
        self._clock_fd = None
        self.price_summary_mode = "regular"
        self.price_summary_title = "Loading..."
        self.price_summary_description = "Fetching current electricity price"
        self.price_summary_compact_description = "Fetching current electricity price"
        self.price_summary_css_class = None
        self._usage_account = self.settings.get_string("octopus-account-number").strip()
        self._usage_epoch = 0
        self._pending_usage = None
        self._usage_dialog = None
        self._usage_memory = None
        self._validated_history = None
        self.usage_refresh_in_progress = False
        self.usage_refresh_attempted = False
        self._usage_refresh_retry_after = 0
        self._usage_synced_at = None
        self.usage_graph_mode = "kwh"
        self.usage_period_mode = "recent"
        self.usage_chart_selected_index = -1
        self.usage_chart_hovered_index = -1
        self.usage_chart_rolling_average = []
        self.usage_chart_reference_value = None
        self._fade_animation_sources = {}
        self._price_chart_signature = None
        self._usage_chart_signature = None
        self._usage_insights_input_signature = None
        self._usage_dashboard_insight = None
        self._usage_daily_costs = []
        self._usage_analysis_generation = 0
        self._usage_analysis_in_progress = False
        self._usage_analysis_queued = False
        self._usage_loading_delay_id = None
        self._usage_chart_surface = None
        self._plan_generation = 0
        self._plan_in_progress = False
        self._plan_queued = None
        self._plan_input_signature = None
        self._closed = False
        self._ui_update_timer_id = None
        self._layout_refresh_id = None
        self._style_handlers = []
        self._adaptive_layout_signature = None
        self._usage_chart_layout_signature = None
        self._standing_charge_fetches = set()
        self._refresh_button_waiting_for_usage = False

        self._connect_signal(self, "destroy", self._on_destroy)
        self._connect_signal(self, "unrealize", self._on_destroy)
        self._connect_signal(self, "close-request", self._on_close_request)
        self._connect_signal(self, "notify::visible", self.on_visibility_change)
        self._connect_signal(self, "notify::is-active", self.on_visibility_change)
        self._connect_signal(self, "notify::default-width", self.on_window_width_changed)
        self._connect_signal(self, "notify::default-height", self.on_window_width_changed)
        self._connect_signal(self, "notify::maximized", self.on_window_state_changed)

        self.network_monitor = Gio.NetworkMonitor.get_default()
        self._network_handler_id = self.network_monitor.connect("network-changed", self._on_network_changed)

        key_controller = Gtk.EventControllerKey.new()
        self._connect_signal(key_controller, "key-pressed", self.on_key_pressed)
        self.add_controller(key_controller)

        self.create_actions()
        self.setup_ui()
        self._refresh_adaptive_layout()
        if self._needs_setup():
            GLib.idle_add(self.on_first_run)
        else:
            if self.main_view_stack.get_visible_child_name() == "usage":
                self._update_usage_insights()
            self.refresh_usage_history_background()
            self.refresh_price()
            self.schedule_next_ui_update()

    def schedule_next_ui_update(self):
        """Use one absolute deadline for half-hours, release and retries."""
        if self._ui_update_timer_id:
            GLib.source_remove(self._ui_update_timer_id)
            self._ui_update_timer_id = None
        if self._closed or self._needs_setup():
            return
        now = datetime.now(UTC)
        boundary = get_price_request_period(now)[0] + timedelta(minutes=30)
        due = self._next_price_refresh_at
        deadline = min(boundary, due) if due and due > now else boundary
        self._next_boundary = boundary
        # CLOCK_REALTIME counts suspend time. A discontinuous clock change
        # makes the descriptor readable even if the deadline moved away.
        if hasattr(os, "timerfd_create"):
            try:
                if self._clock_fd is None:
                    self._clock_fd = os.timerfd_create(time.CLOCK_REALTIME, flags=os.TFD_NONBLOCK)
                os.timerfd_settime(self._clock_fd, flags=os.TFD_TIMER_ABSTIME | os.TFD_TIMER_CANCEL_ON_SET,
                                   initial=deadline.timestamp())
                self._ui_update_timer_id = GLib.unix_fd_add_full(
                    GLib.PRIORITY_DEFAULT, self._clock_fd, GLib.IOCondition.IN, self._clock_ready,
                )
                return
            except OSError:
                if self._clock_fd is not None:
                    os.close(self._clock_fd)
                    self._clock_fd = None
        delay = math.ceil((deadline - now).total_seconds() * 1000)
        self._ui_update_timer_id = GLib.timeout_add(max(1, delay), self._on_ui_update_timer)

    def _clock_ready(self, fd, _condition, *_args):
        try:
            os.read(fd, 8)
        except OSError:
            self._next_boundary = datetime.now(UTC)
        return self._on_ui_update_timer()

    def _on_ui_update_timer(self):
        self._ui_update_timer_id = None
        if self._closed or self._needs_setup():
            return False
        if datetime.now(UTC) >= self._next_boundary:
            if self.main_view_stack.get_visible_child_name() != "plan":
                self._invalidate_plan()
            self.update_current_price()
            if self.main_view_stack.get_visible_child_name() == "usage":
                self.refresh_usage_history_background()
        self._on_data_fetch_timer()
        self.schedule_next_ui_update()
        return False

    def _on_data_fetch_timer(self):
        now = datetime.now(UK_TIMEZONE)
        if (
            self._next_price_refresh_at is not None
            and now >= self._next_price_refresh_at
            and not self._needs_setup()
            and not self.price_refresh_in_progress
            and self.network_monitor.get_network_available()
            and self.refresh_price(force=True)
        ):
            # The result callback chooses either a retry or tomorrow's release.
            self._next_price_refresh_at = None
        return True

    def _on_network_changed(self, _monitor, network_available):
        if network_available:
            self._on_data_fetch_timer()
            self._usage_refresh_retry_after = 0
            if self.main_view_stack.get_visible_child_name() == "usage" and not self._needs_setup():
                self.refresh_usage_history_background()

    def _schedule_price_refresh_after_result(self, outcome):
        now = datetime.now(UK_TIMEZONE)
        next_release = next_price_release_check(now)
        if outcome in {"incomplete", "retryable-error"}:
            attempt = self._price_retry_attempt
            if attempt < len(PRICE_RETRY_DELAYS_SECONDS):
                delay = PRICE_RETRY_DELAYS_SECONDS[attempt]
            else:
                # Double beyond the initial sequence; a day is enough to reach
                # the next release, even across the autumn clock change.
                delay = PRICE_RETRY_DELAYS_SECONDS[-1] * 2 ** min(
                    attempt - len(PRICE_RETRY_DELAYS_SECONDS) + 1, 5
                )
            retry_at = now.astimezone(UTC) + timedelta(seconds=delay)
            self._next_price_refresh_at = min(retry_at, next_release)
            self._price_retry_attempt = 0 if retry_at >= next_release else attempt + 1
            logger.debug("Next price retry: %s", self._next_price_refresh_at.isoformat())
            if getattr(self, "current_price_data", None) is not None:
                self.status_label.set_text(
                    "The forecast is incomplete. The app will retry automatically."
                    if outcome == "incomplete"
                    else "Could not refresh the forecast. The app will retry automatically."
                )
            return

        self._price_retry_attempt = 0
        self._next_price_refresh_at = next_release
        logger.debug("Next scheduled price refresh: %s", self._next_price_refresh_at.isoformat())

    def create_headerbar_widget(self):
        """Create the application's header bar."""
        header_bar = Adw.HeaderBar.new()
        self.header_title_widget = Adw.WindowTitle.new("Agile Rates", "")
        header_bar.set_title_widget(self.header_title_widget)

        # Refresh button on the left.
        self.header_refresh_button = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        self.header_refresh_button.set_tooltip_text("Refresh")
        self.header_refresh_button.add_css_class("flat")
        self._connect_signal(self.header_refresh_button, 'clicked', self.on_refresh_clicked)
        header_bar.pack_start(self.header_refresh_button)

        # Menu button on the right for About/Quit/Preferences actions.
        menu_button = Gtk.MenuButton.new()
        menu_button.set_icon_name("open-menu-symbolic")
        menu_button.set_tooltip_text("Main Menu")

        menu_model = Gio.Menu.new()
        menu_model.append("Preferences", "app.preferences")
        menu_model.append("About", "app.about")
        menu_model.append("Quit", "app.quit")
        menu_button.set_menu_model(menu_model)
        header_bar.pack_end(menu_button)

        self.menu_button = menu_button
        return header_bar

    def _connect_signal(self, source, *args):
        handler = source.connect(*args)
        self._signal_handlers.append((source, handler))
        return handler

    def _set_draw_func(self, area, *args):
        area.set_draw_func(*args)
        self._draw_areas.append(area)

    def _add_action(self, action):
        app = self.get_application()
        app.add_action(action)
        self._owned_actions.append((app, action))

    def create_actions(self):
        """
        Creates and registers application-level actions (e.g., About, Quit, Preferences).
        """
        # About action, triggered by clicking "About" in the menu.
        about_action = Gio.SimpleAction.new("about", None)
        self._connect_signal(about_action, "activate", self.on_about_action)
        self._add_action(about_action)

        # Quit action, triggered by "Quit" in the menu or Ctrl+Q.
        quit_action = Gio.SimpleAction.new("quit", None)
        self._connect_signal(quit_action, "activate", self.on_quit_action)
        self._add_action(quit_action)
        self.get_application().set_accels_for_action("app.quit", ["<primary>q"])

        # Preferences action, opens the settings dialog
        preferences_action = Gio.SimpleAction.new("preferences", None)
        self._connect_signal(preferences_action, "activate", self.on_preferences_action)
        self._add_action(preferences_action)
        self.get_application().set_accels_for_action("app.preferences", ["<primary>comma"])

        setup_action = Gio.SimpleAction.new("setup", None)
        self._connect_signal(setup_action, "activate", self.on_setup_action)
        self._add_action(setup_action)

        # Refresh action, triggers a data refresh
        refresh_action = Gio.SimpleAction.new("refresh", None)
        self._connect_signal(refresh_action, "activate", self.on_refresh_clicked)
        self._add_action(refresh_action)
        self.get_application().set_accels_for_action("app.refresh", ["<primary>r"])

        # Find cheapest time action
        find_cheapest_action = Gio.SimpleAction.new("find_cheapest", None)
        self._connect_signal(find_cheapest_action, "activate", self.on_find_cheapest_action)
        self._add_action(find_cheapest_action)
        self.get_application().set_accels_for_action("app.find_cheapest", ["<primary>f"])

        help_action = Gio.SimpleAction.new("show-help-overlay", None)
        self._connect_signal(help_action, "activate", self.on_show_help_overlay)
        self._add_action(help_action)
        self.get_application().set_accels_for_action("app.show-help-overlay", ["question"])

    def on_find_cheapest_action(self, action, param):
        """
        Opens the planning workspace and focuses the duration control.
        """
        self.main_view_stack.set_visible_child_name("plan")

        def focus_duration_control():
            self.duration_spin_button.grab_focus()
            return False

        GLib.idle_add(focus_duration_control)

    def _clamp_float_setting(self, key, minimum, maximum, default):
        value = self.settings.get_double(key)
        if value < minimum or value > maximum:
            return default
        return value

    def _clamp_int_setting(self, key, minimum, maximum, default):
        value = self.settings.get_int(key)
        if value < minimum or value > maximum:
            return default
        return value

    def _create_summary_value_row(self, title):
        row = Adw.ActionRow.new()
        row.set_title(title)
        row.set_selectable(False)
        row.set_activatable(False)
        value_label = Gtk.Label.new()
        value_label.set_xalign(1)
        value_label.set_hexpand(True)
        row.add_suffix(value_label)
        return row, value_label

    def _create_usage_metric_card(self, title, icon_name):
        card = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.add_css_class("usage-metric-card")
        card.set_hexpand(True)

        heading = Gtk.Box.new(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        icon = Gtk.Image.new_from_icon_name(icon_name)
        icon.add_css_class("dim-label")
        heading.append(icon)
        title_label = Gtk.Label.new(title)
        title_label.set_halign(Gtk.Align.START)
        title_label.set_wrap(True)
        title_label.add_css_class("caption")
        title_label.add_css_class("dim-label")
        heading.append(title_label)
        card.append(heading)

        value_label = Gtk.Label.new("—")
        value_label.set_halign(Gtk.Align.START)
        value_label.set_wrap(True)
        value_label.add_css_class("usage-metric-value")
        card.append(value_label)

        detail_label = Gtk.Label.new("")
        detail_label.set_halign(Gtk.Align.START)
        detail_label.set_wrap(True)
        detail_label.set_xalign(0)
        detail_label.add_css_class("caption")
        detail_label.add_css_class("dim-label")
        card.append(detail_label)
        return card, title_label, value_label, detail_label

    def on_key_pressed(self, controller, keyval, keycode, modifier):
        """
        Handles key press events for the main window.
        """
        if keyval == Gdk.KEY_question:
            self.on_show_help_overlay(None, None)
            return True

        return False

    def on_show_help_overlay(self, action, param):
        builder = Gtk.Builder.new_from_resource(
            "/com/nedrichards/octopusagile/gtk/help-overlay.ui"
        )
        help_window = builder.get_object("help_overlay")
        help_window.set_transient_for(self)
        help_window.present()

    def on_about_action(self, action, param):
        """
        Displays the About dialog.
        """
        about_dialog = Adw.AboutDialog(
            application_name="Agile Rates",
            application_icon="com.nedrichards.octopusagile",
            developer_name="Nick Richards",
            version="1.0.35",
            website="https://www.nedrichards.com/2026/05/agile-rates-after-launch/",
            copyright="© 2026 Nick Richards",
            license_type=Gtk.License.GPL_3_0
        )
        about_dialog.add_link("Source Code", "https://github.com/nedrichards/octopus-agile-energy")
        about_dialog.add_link(
            "GB electricity-region boundaries",
            "https://northernpowergrid.opendatasoft.com/p/opendatalicence/",
        )
        about_dialog.add_legal_section(
            "Data sources",
            "Supported by Northern Powergrid Open Data",
            Gtk.License.CUSTOM,
            "Electricity-region boundary data is separately licensed under the "
            "Northern Powergrid Open Data Licence v1.0. Northern Powergrid does not endorse this application.",
        )
        about_dialog.present(self)

    def on_visibility_change(self, *args):
        if self._closed:
            return
        if not self.is_visible() or not self.is_active():
            if self._plan_timer_id:
                GLib.source_remove(self._plan_timer_id)
                self._plan_timer_id = None
            return
        self._queue_adaptive_layout()
        if self._needs_setup():
            return
        self._on_data_fetch_timer()
        now = datetime.now(UTC)
        if (self.current_price_data and not self.current_price_data["valid_from"] <= now < self.current_price_data["valid_to"]
                or self.all_prices and not self.current_price_data and not self._price_blocked):
            self._invalidate_plan()
            self.update_current_price()
        if self.main_view_stack.get_visible_child_name() == "usage":
            self.refresh_usage_history_background()
        elif self.main_view_stack.get_visible_child_name() == "plan":
            self._update_plan_comparison()
        self.schedule_next_ui_update()

    def on_quit_action(self, action, param):
        """
        Quits the application.
        """
        self.get_application().quit()

    @staticmethod
    def _draft_settings():
        draft = Gio.Settings.new("com.nedrichards.octopusagile")
        draft.delay()
        return draft

    def on_preferences_action(self, action, param):
        """
        Opens the Preferences window.
        """
        if not self.preferences_window:
            self.preferences_window = PreferencesDialog(settings=self._draft_settings(), refresh_usage=self._recheck_older_usage)
            self._connect_signal(self.preferences_window, "closed", self.on_preferences_hidden)

        if self.preferences_window._closed:
            # A keyring operation is still completing. Reopen from live settings afterwards.
            self.preferences_window.when_credentials_saved(self._reopen_preferences)
            return
        self.preferences_window.present(self)

    def _reopen_preferences(self, saved):
        if saved and not self._closed and self.preferences_window is None:
            self.on_preferences_action(None, None)

    def on_setup_action(self, action, param):
        self.present_setup_window()

    def on_preferences_hidden(self, window):
        """
        Handles the closing of the preferences window.
        """
        window.when_credentials_saved(self._on_preferences_credentials_saved)

    def _on_preferences_credentials_saved(self, saved):
        if self._closed:
            return
        dialog = self.preferences_window
        account = dialog.settings.get_string("octopus-account-number").strip()
        invalid = account and not ACCOUNT_NUMBER_PATTERN.fullmatch(account)
        if not saved or invalid:
            dialog._closed = False
            dialog._set_auto_detect_button_state(True)
            dialog._set_refresh_usage_button_state(True)
            dialog._set_auto_detect_status(
                "Enter a valid account number or clear the field to disconnect." if invalid else
                "Could not save your API key. Check the password store and try again."
            )
            dialog.present(self)
            return
        key_changed = bool(dialog._credential_revision)
        self._applying_settings = True
        try:
            dialog.settings.apply()
        finally:
            self._applying_settings = False
        self.preferences_window = None
        self._disconnect_dialog(dialog)
        self._apply_account_changes(dialog._credential_revision != dialog._usage_revision)
        if self._configured_tariff() != self._price_identity or (key_changed and self._price_identity[1] == "INTELLIGENT"):
            self._invalidate_prices()
            self.refresh_price(force=True)

    def on_first_run(self):
        """
        Shows a welcome message and opens the setup assistant.
        """
        self._set_price_summary(
            "Welcome to Agile Rates",
            "Complete setup to start seeing electricity prices.",
            compact_description="Complete setup to continue.",
        )
        self._set_price_empty_state(
            "Set up electricity prices",
            "Choose your tariff and region to see current and upcoming prices.",
            button_label="Open Setup",
            action_name="app.setup",
        )
        self.present_setup_window()
        return False

    def present_setup_window(self):
        if not self.setup_window:
            self.setup_window = SetupWindow(
                settings=self._draft_settings(),
                parent=self,
                on_complete=self.on_setup_complete,
            )
            self._connect_signal(self.setup_window, "close-request", self.on_setup_closed)

        self.setup_window.present()

    def on_setup_closed(self, window):
        window.on_complete = None
        self._disconnect_dialog(window)
        self.setup_window = None
        return False

    def _disconnect_dialog(self, window):
        handlers = []
        for source, handler in self._signal_handlers:
            if source == window:
                source.disconnect(handler)
            else:
                handlers.append((source, handler))
        self._signal_handlers = handlers

    def on_setup_complete(self):
        self._applying_settings = True
        try:
            self.setup_window.settings.apply()
        finally:
            self._applying_settings = False
        self._apply_account_changes(bool(self.setup_window._credential_revision))
        if self.main_view_stack.get_visible_child_name() == "usage":
            self._update_usage_insights()
        self._invalidate_prices()
        self.refresh_price(force=True)
        self.schedule_next_ui_update()

    def _configured_tariff(self):
        return tuple(self.settings.get_string(key) for key in (
            "selected-tariff-code", "selected-tariff-type", "selected-region-code",
        ))

    def _invalidate_plan(self):
        self._plan_generation += 1
        self._plan_queued = None
        self._plan_input_signature = None
        self.best_slot_start_time = self.best_slot_end_time = self.best_slot_average_price = None
        self.price_chart.set_highlight_range(None, None)
        self.plan_price_chart.set_highlight_range(None, None)
        self._clear_plan_comparison()

    def _invalidate_prices(self):
        self._fetch_generation += 1
        self._price_identity = self._configured_tariff()
        self._price_retry_attempt = 0
        self._price_synced_at = None
        self._next_price_refresh_at = None
        self.all_prices = []
        self.chart_prices = []
        self.current_price_data = None
        self.plan_comparison_start_time = None
        self._invalidate_plan()
        self._apply_plan_presentation(None, None, None)
        self._update_price_charts([], -1)
        self._set_last_updated_label(self.time_label, None)
        self._refresh_usage_estimate()

    def _needs_setup(self):
        return (
            not self.settings.get_boolean("setup-completed")
            or not self.settings.get_string("selected-tariff-code")
        )

    def on_setting_changed(self, settings, key):
        """
        Callback for when a GSettings key changes. Triggers a price refresh.
        """
        if key == "selected-tariff-type":
            self._update_window_title()

        if self._applying_settings or self._price_identity == self._configured_tariff():
            return
        self._invalidate_prices()
        self.refresh_price(force=True)

    def on_usage_account_changed(self, _settings, _key):
        if not self._applying_settings:
            self._apply_account_changes(False)

    def _update_window_title(self):
        tariff_type = self.settings.get_string("selected-tariff-type")
        title = "Agile Rates"
        subtitle = {
            "DUAL": "Day/night tariff",
            'AGILE': "Agile tariff",
            'GO': "Go tariff",
            'INTELLIGENT': "Intelligent Go tariff",
        }.get(tariff_type, "")

        self.set_title(title)
        if hasattr(self, 'header_title_widget'):
            self.header_title_widget.set_title(title)
            self.header_title_widget.set_subtitle(subtitle)

    def setup_ui(self):
        """
        Sets up the main user interface layout using Gtk.Box and Adwaita widgets.
        The entire content is now wrapped in a Gtk.ScrolledWindow.
        """
        # Get the configured header bar widget.
        header_bar = self.create_headerbar_widget()

        # Root vertical box that will hold the header bar and the main scrollable content.
        root_vbox = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        root_vbox.append(header_bar)  # Header bar is the first child of the root box.

        # Main content area. Individual sections decide whether they should clamp.
        overall_content_box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=20)
        self.overall_content_box = overall_content_box

        top_content_box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.top_content_box = top_content_box
        top_clamp = Adw.Clamp.new()
        top_clamp.set_child(top_content_box)

        bottom_content_box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.bottom_content_box = bottom_content_box

        overall_content_box.append(top_clamp)

        # Create a scrolled window for the entire main content.
        # Adw.ApplicationWindow handles scrolling of its main content, so this Gtk.ScrolledWindow
        # should now contain the clamp, and be placed inside the root_vbox.
        scrolled_content = Gtk.ScrolledWindow.new()
        scrolled_content.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled_content.set_vexpand(True)
        scrolled_content.set_child(overall_content_box)

        # Usage page content. The chart mirrors the price tab by staying outside
        # the clamp, while the preference-style rows remain constrained.
        usage_page_box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.usage_page_box = usage_page_box

        usage_content_box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        self.usage_content_box = usage_content_box
        usage_clamp = Adw.Clamp.new()
        self.usage_clamp = usage_clamp
        usage_clamp.set_child(usage_content_box)
        usage_page_box.append(usage_clamp)

        usage_scroll = Gtk.ScrolledWindow.new()
        usage_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        usage_scroll.set_vexpand(True)
        usage_scroll.set_child(usage_page_box)

        self.usage_state_stack = Gtk.Stack.new()
        self.usage_state_stack.set_vexpand(True)
        self.usage_state_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.usage_state_stack.set_transition_duration(200)
        self.usage_state_stack.add_named(self._build_usage_empty_page(), "empty")
        self.usage_state_stack.add_named(self._build_usage_loading_page(), "loading")
        self.usage_state_stack.add_named(usage_scroll, "content")
        self.usage_state_stack.add_named(Gtk.Box.new(Gtk.Orientation.VERTICAL, 0), "pending")
        self.usage_state_stack.set_visible_child_name("pending")
        self._usage_loading_delay_id = GLib.timeout_add(200, self._show_delayed_usage_loading)

        # Planning page. It stacks on compact and regular windows, then becomes
        # a chart-and-controls workspace when enough width is available.
        self.plan_page_box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.plan_layout_view = Adw.MultiLayoutView.new()
        self.plan_layout_view.set_valign(Gtk.Align.START)
        self.plan_layout_view.set_hexpand(True)
        self.plan_page_box.append(self.plan_layout_view)

        self.plan_chart_column = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.plan_chart_column.set_hexpand(True)
        self.plan_chart_column.add_css_class("chart-background")
        self.plan_chart_scroller = Gtk.ScrolledWindow.new()
        self.plan_chart_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self.plan_chart_scroller.set_hexpand(True)
        self.plan_chart_scroller.set_propagate_natural_height(True)
        self.plan_price_chart = PriceChartWidget()
        self.plan_price_chart.set_vexpand(True)
        self.plan_chart_scroller.set_child(self.plan_price_chart)
        self.plan_price_chart.set_horizontal_adjustment(
            self.plan_chart_scroller.get_hadjustment()
        )
        self.plan_chart_column.append(self.plan_chart_scroller)

        plan_scroll = Gtk.ScrolledWindow.new()
        plan_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        plan_scroll.set_vexpand(True)
        plan_scroll.set_child(self.plan_page_box)

        usage_chart_box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        usage_chart_box.add_css_class("chart-background")
        self.usage_chart_box = usage_chart_box
        usage_page_box.prepend(usage_chart_box)

        self.usage_chart_scroller = Gtk.ScrolledWindow.new()
        self.usage_chart_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self.usage_chart_scroller.set_hexpand(True)
        self.usage_chart_scroller.set_propagate_natural_height(True)

        usage_chart_toolbar = Gtk.Box.new(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        usage_chart_toolbar.set_hexpand(True)
        self.usage_chart_toolbar = usage_chart_toolbar

        self.usage_period_box = Gtk.DropDown.new_from_strings(["30 days", "12 months", "24 months", "5 years"])
        self.usage_period_box.update_property([Gtk.AccessibleProperty.LABEL], ["Usage chart period"])
        self._connect_signal(self.usage_period_box, "notify::selected", self.on_usage_period_changed)
        usage_chart_toolbar.append(self.usage_period_box)

        usage_toolbar_spacer = Gtk.Box.new(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        usage_toolbar_spacer.set_hexpand(True)
        usage_chart_toolbar.append(usage_toolbar_spacer)

        usage_chart_mode_box = Gtk.Box.new(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        usage_chart_mode_box.set_halign(Gtk.Align.END)
        usage_chart_mode_box.add_css_class("linked")
        self.usage_chart_mode_box = usage_chart_mode_box
        self.usage_kwh_button = Gtk.ToggleButton.new_with_label("kWh")
        self.usage_kwh_button.set_active(True)
        self.usage_kwh_button.set_tooltip_text("Daily electricity consumption.")
        self.usage_energy_cost_button = Gtk.ToggleButton.new_with_label("£ Energy")
        self.usage_energy_cost_button.set_group(self.usage_kwh_button)
        self.usage_energy_cost_button.set_tooltip_text("Daily energy cost from matched usage and unit rates, excluding standing charge.")
        self.usage_total_cost_button = Gtk.ToggleButton.new_with_label("£ Total")
        self.usage_total_cost_button.set_group(self.usage_kwh_button)
        self.usage_total_cost_button.set_tooltip_text("Daily total cost from matched usage, unit rates, and standing charge.")
        self._connect_signal(self.usage_kwh_button, "toggled", self.on_usage_graph_mode_toggled, "kwh")
        self._connect_signal(self.usage_energy_cost_button, "toggled", self.on_usage_graph_mode_toggled, "energy_cost_gbp")
        self._connect_signal(self.usage_total_cost_button, "toggled", self.on_usage_graph_mode_toggled, "total_cost_gbp")
        usage_chart_mode_box.append(self.usage_kwh_button)
        usage_chart_mode_box.append(self.usage_energy_cost_button)
        usage_chart_mode_box.append(self.usage_total_cost_button)
        usage_chart_toolbar.append(usage_chart_mode_box)
        usage_chart_box.append(usage_chart_toolbar)

        usage_chart_legend = Gtk.FlowBox.new()
        usage_chart_legend.set_selection_mode(Gtk.SelectionMode.NONE)
        usage_chart_legend.set_halign(Gtk.Align.START)
        usage_chart_legend.set_row_spacing(4)
        usage_chart_legend.set_column_spacing(14)
        usage_chart_legend.set_min_children_per_line(1)
        usage_chart_legend.set_max_children_per_line(3)
        usage_chart_legend.set_margin_start(12)
        usage_chart_legend.set_margin_end(12)
        usage_chart_legend.set_margin_top(4)
        usage_chart_legend.set_margin_bottom(2)
        self.usage_chart_legend = usage_chart_legend
        bar_legend, self.usage_chart_legend_bar_label = self._create_usage_legend_item(
            "Daily usage",
            "bar",
        )
        line_legend, self.usage_chart_legend_line_label = self._create_usage_legend_item(
            "7-day average",
            "line",
        )
        confidence_legend, self.usage_chart_legend_confidence_label = (
            self._create_usage_legend_item("Incomplete", "incomplete")
        )
        usage_chart_legend.append(bar_legend)
        usage_chart_legend.append(line_legend)
        usage_chart_legend.append(confidence_legend)
        usage_chart_box.append(usage_chart_legend)

        self.usage_chart_area = Gtk.Overlay.new()
        self.usage_chart_area.set_hexpand(True)
        self.usage_chart_area.set_vexpand(False)
        self.usage_chart_area.set_focusable(True)
        self.usage_chart_area.set_focus_on_click(True)
        self.usage_chart_area.set_accessible_role(Gtk.AccessibleRole.SLIDER)
        self.usage_chart_base_area = Gtk.DrawingArea.new()
        self.usage_chart_base_area.set_hexpand(True)
        self.usage_chart_base_area.set_vexpand(True)
        self._set_draw_func(self.usage_chart_base_area, self._draw_usage_chart)
        self.usage_chart_area.set_child(self.usage_chart_base_area)
        self.usage_chart_interaction_area = Gtk.DrawingArea.new()
        self.usage_chart_interaction_area.set_hexpand(True)
        self.usage_chart_interaction_area.set_vexpand(True)
        self.usage_chart_interaction_area.set_can_target(False)
        self._set_draw_func(self.usage_chart_interaction_area, self._draw_usage_chart_interaction)
        self.usage_chart_area.add_overlay(self.usage_chart_interaction_area)
        self._connect_usage_chart_style_updates()
        self.usage_chart_points = []
        self.usage_chart_dates = []
        self.usage_chart_daily_data = []
        self.usage_chart_scroller.set_child(self.usage_chart_area)
        self.usage_chart_area.set_has_tooltip(True)
        self._connect_signal(self.usage_chart_area, "query-tooltip", self.on_usage_chart_query_tooltip)
        usage_motion_controller = Gtk.EventControllerMotion.new()
        self._connect_signal(usage_motion_controller, "motion", self.on_usage_chart_motion)
        self._connect_signal(usage_motion_controller, "leave", self.on_usage_chart_leave)
        self.usage_chart_area.add_controller(usage_motion_controller)
        usage_click_controller = Gtk.GestureClick.new()
        self._connect_signal(usage_click_controller, "pressed", self.on_usage_chart_click)
        self.usage_chart_area.add_controller(usage_click_controller)
        usage_key_controller = Gtk.EventControllerKey.new()
        self._connect_signal(usage_key_controller, "key-pressed", self.on_usage_chart_key_pressed)
        self.usage_chart_area.add_controller(usage_key_controller)
        usage_chart_box.append(self.usage_chart_scroller)

        usage_selected_day_box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        usage_selected_day_box.set_margin_start(12)
        usage_selected_day_box.set_margin_end(12)
        usage_selected_day_box.set_margin_bottom(10)
        usage_selected_day_box.set_visible(False)
        self.usage_selected_day_box = usage_selected_day_box

        self.usage_selected_day_title = Gtk.Label.new("")
        self.usage_selected_day_title.set_halign(Gtk.Align.START)
        self.usage_selected_day_title.add_css_class("heading")
        usage_selected_day_box.append(self.usage_selected_day_title)

        self.usage_selected_day_detail = Gtk.Label.new("")
        self.usage_selected_day_detail.set_halign(Gtk.Align.START)
        self.usage_selected_day_detail.set_wrap(True)
        self.usage_selected_day_detail.add_css_class("dim-label")
        usage_selected_day_box.append(self.usage_selected_day_detail)
        usage_chart_box.append(usage_selected_day_box)
        self._update_usage_chart_accessible_summary()

        paid_rate_group = Adw.PreferencesGroup()
        paid_rate_group.set_title("Rolling 30-day price paid")
        paid_rate_group.set_description("Your usage-weighted energy price, excluding standing charges.")
        self.paid_rate_chart = PaidRateChart()
        paid_rate_group.add(self.paid_rate_chart)
        usage_content_box.append(paid_rate_group)

        usage_group = Adw.PreferencesGroup()
        usage_group.set_title("Usage")
        usage_content_box.append(usage_group)

        self.usage_insights_row = Adw.ActionRow.new()
        self.usage_insights_row.set_title("Recent usage trends")
        self.usage_insights_row.set_subtitle("Refresh usage history in Preferences to fill this section.")
        usage_group.add(self.usage_insights_row)

        self.usage_avg_row = Adw.ActionRow.new()
        self.usage_avg_row.set_title("Average daily consumption")
        self.usage_avg_row.add_prefix(Gtk.Image.new_from_icon_name("weather-clear-symbolic"))
        self.usage_avg_label = Gtk.Label.new("—")
        self.usage_avg_row.add_suffix(self.usage_avg_label)
        usage_group.add(self.usage_avg_row)

        self.usage_trend_row = Adw.ActionRow.new()
        self.usage_trend_row.set_title("Seven-day trend")
        self.usage_trend_row.add_prefix(Gtk.Image.new_from_icon_name("view-sort-descending-symbolic"))
        self.usage_trend_label = Gtk.Label.new("—")
        self.usage_trend_row.add_suffix(self.usage_trend_label)
        usage_group.add(self.usage_trend_row)

        self.usage_month_row = Adw.ActionRow.new()
        self.usage_month_row.set_title("Estimated monthly consumption")
        self.usage_month_row.add_prefix(Gtk.Image.new_from_icon_name("x-office-calendar-symbolic"))
        self.usage_month_label = Gtk.Label.new("—")
        self.usage_month_row.add_suffix(self.usage_month_label)
        usage_group.add(self.usage_month_row)

        usage_patterns_group = Adw.PreferencesGroup()
        usage_patterns_group.set_title("Usage Patterns")
        usage_patterns_group.set_description(
            "Daily demand shape from complete usage data."
        )
        self.usage_patterns_group = usage_patterns_group
        usage_content_box.append(usage_patterns_group)

        self.baseline_load_row = Adw.ActionRow.new()
        self.baseline_load_row.set_title("Always-on baseline")
        self.baseline_load_row.set_subtitle("Waiting for complete usage days.")
        self.baseline_load_row.add_prefix(Gtk.Image.new_from_icon_name("power-profile-balanced-symbolic"))
        self.baseline_load_label = Gtk.Label.new("—")
        self.baseline_load_row.add_suffix(self.baseline_load_label)
        usage_patterns_group.add(self.baseline_load_row)

        self.peak_usage_row = Adw.ActionRow.new()
        self.peak_usage_row.set_title("Peak usage period")
        self.peak_usage_row.set_subtitle("Waiting for usage samples.")
        self.peak_usage_row.add_prefix(Gtk.Image.new_from_icon_name("appointment-soon-symbolic"))
        self.peak_usage_label = Gtk.Label.new("—")
        self.peak_usage_row.add_suffix(self.peak_usage_label)
        usage_patterns_group.add(self.peak_usage_row)

        self.cheap_rate_row = Adw.ActionRow.new()
        self.cheap_rate_row.set_title("Cheap-rate usage")
        self.cheap_rate_row.set_subtitle("Waiting for matched historical rates.")
        self.cheap_rate_row.add_prefix(Gtk.Image.new_from_icon_name("starred-symbolic"))
        self.cheap_rate_label = Gtk.Label.new("—")
        self.cheap_rate_row.add_suffix(self.cheap_rate_label)
        usage_patterns_group.add(self.cheap_rate_row)

        spending_group = Adw.PreferencesGroup()
        spending_group.set_title("Estimated Spend")
        spending_group.set_description("Waiting for historical usage and rate data.")
        self.spending_group = spending_group
        usage_content_box.append(spending_group)

        self.cost_daily_row = Adw.ActionRow.new()
        self.cost_daily_row.set_title("Average daily energy spend")
        self.cost_daily_row.set_subtitle("Energy charges only.")
        self.cost_daily_row.add_prefix(Gtk.Image.new_from_icon_name("accessories-calculator-symbolic"))
        self.cost_daily_label = Gtk.Label.new("—")
        self.cost_daily_row.add_suffix(self.cost_daily_label)
        spending_group.add(self.cost_daily_row)

        self.cost_total_daily_row = Adw.ActionRow.new()
        self.cost_total_daily_row.set_title("Average daily total spend")
        self.cost_total_daily_row.set_subtitle("Includes the standing charge.")
        self.cost_total_daily_row.add_prefix(Gtk.Image.new_from_icon_name("accessories-calculator-symbolic"))
        self.cost_total_daily_label = Gtk.Label.new("—")
        self.cost_total_daily_row.add_suffix(self.cost_total_daily_label)
        spending_group.add(self.cost_total_daily_row)

        self.cost_trend_row = Adw.ActionRow.new()
        self.cost_trend_row.set_title("Historical spend trend")
        self.cost_trend_row.set_subtitle("Needs 14 complete days with matched historical rates.")
        self.cost_trend_row.add_prefix(Gtk.Image.new_from_icon_name("view-sort-descending-symbolic"))
        self.cost_trend_label = Gtk.Label.new("—")
        self.cost_trend_row.add_suffix(self.cost_trend_label)
        spending_group.add(self.cost_trend_row)

        self.cost_month_row = Adw.ActionRow.new()
        self.cost_month_row.set_title("Estimated monthly total spend")
        self.cost_month_row.set_subtitle("Thirty times the average daily total.")
        self.cost_month_row.add_prefix(Gtk.Image.new_from_icon_name("x-office-spreadsheet-symbolic"))
        self.cost_month_label = Gtk.Label.new("—")
        self.cost_month_row.add_suffix(self.cost_month_label)
        spending_group.add(self.cost_month_row)

        for row in (
            self.baseline_load_row,
            self.peak_usage_row,
            self.cheap_rate_row,
            self.cost_daily_row,
            self.cost_total_daily_row,
            self.cost_trend_row,
            self.cost_month_row,
        ):
            row.set_size_request(-1, 84)

        self.usage_updated_label = Gtk.Label.new()
        self.usage_updated_label.set_markup("<span size='small'>Last updated: Never</span>")
        self.usage_updated_label.set_halign(Gtk.Align.END)
        self.usage_updated_label.set_margin_top(10)
        self.usage_updated_label.set_margin_end(10)
        usage_content_box.append(self.usage_updated_label)

        usage_content_box.remove(usage_patterns_group)
        usage_content_box.remove(spending_group)
        usage_content_box.remove(self.usage_updated_label)
        self.usage_details_layout_view = Adw.MultiLayoutView.new()
        self.usage_details_layout_view.set_valign(Gtk.Align.START)
        self.usage_details_layout_view.set_hexpand(True)

        narrow_usage_details = Gtk.Box.new(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=USAGE_COLUMN_SPACING,
        )
        narrow_usage_details.append(Adw.LayoutSlot.new("usage-patterns"))
        narrow_usage_details.append(Adw.LayoutSlot.new("historical-spend"))
        narrow_usage_details_layout = Adw.Layout.new(narrow_usage_details)
        narrow_usage_details_layout.set_name("narrow")

        wide_usage_details = Gtk.Box.new(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=USAGE_DETAILS_COLUMN_SPACING,
        )
        wide_usage_details.set_valign(Gtk.Align.START)
        patterns_slot = Adw.LayoutSlot.new("usage-patterns")
        patterns_slot.set_hexpand(True)
        spend_slot = Adw.LayoutSlot.new("historical-spend")
        spend_slot.set_hexpand(True)
        wide_usage_details.append(patterns_slot)
        wide_usage_details.append(spend_slot)
        wide_usage_details_layout = Adw.Layout.new(wide_usage_details)
        wide_usage_details_layout.set_name("wide")

        self.usage_details_layout_view.add_layout(narrow_usage_details_layout)
        self.usage_details_layout_view.add_layout(wide_usage_details_layout)
        self.usage_details_layout_view.set_child("usage-patterns", usage_patterns_group)
        self.usage_details_layout_view.set_child("historical-spend", spending_group)
        self.usage_details_layout_view.set_layout_name("narrow")
        usage_content_box.append(self.usage_details_layout_view)
        usage_content_box.append(self.usage_updated_label)

        usage_group.set_visible(False)
        self.usage_overview_pane = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.usage_overview_pane.set_valign(Gtk.Align.START)
        overview_heading = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.usage_overview_title = Gtk.Label.new("Last 30 complete days")
        self.usage_overview_title.set_halign(Gtk.Align.START)
        self.usage_overview_title.add_css_class("title-3")
        overview_heading.append(self.usage_overview_title)
        self.usage_overview_description = Gtk.Label.new(
            "A recent baseline that does not count today until it is complete."
        )
        self.usage_overview_description.set_halign(Gtk.Align.START)
        self.usage_overview_description.set_xalign(0)
        self.usage_overview_description.set_wrap(True)
        self.usage_overview_description.add_css_class("caption")
        self.usage_overview_description.add_css_class("dim-label")
        overview_heading.append(self.usage_overview_description)
        self.usage_overview_pane.append(overview_heading)

        usage_metrics = Gtk.Grid.new()
        usage_metrics.set_column_homogeneous(True)
        usage_metrics.set_row_homogeneous(True)
        usage_metrics.set_column_spacing(8)
        usage_metrics.set_row_spacing(8)
        self.usage_metrics = usage_metrics

        metric_specs = (
            ("average", "Daily average", "weather-clear-symbolic"),
            ("change", "Recent change", "view-sort-descending-symbolic"),
            ("monthly", "Monthly guide", "x-office-calendar-symbolic"),
            ("rate", "Cheap-rate use", "starred-symbolic"),
        )
        self.usage_metric_widgets = {}
        for index, (key, title, icon_name) in enumerate(metric_specs):
            card, title_label, value_label, detail_label = self._create_usage_metric_card(
                title,
                icon_name,
            )
            card.set_vexpand(True)
            usage_metrics.attach(card, index % 2, index // 2, 1, 1)
            self.usage_metric_widgets[key] = (title_label, value_label, detail_label)
        self.usage_overview_pane.append(usage_metrics)

        usage_page_box.remove(usage_chart_box)
        self.usage_layout_view = Adw.MultiLayoutView.new()
        self.usage_layout_view.set_valign(Gtk.Align.START)
        self.usage_layout_view.set_hexpand(True)

        narrow_usage_box = Gtk.Box.new(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=USAGE_COLUMN_SPACING,
        )
        narrow_usage_box.append(Adw.LayoutSlot.new("usage-overview"))
        narrow_usage_box.append(Adw.LayoutSlot.new("usage-chart"))
        narrow_usage_layout = Adw.Layout.new(narrow_usage_box)
        narrow_usage_layout.set_name("narrow")

        wide_usage_box = Gtk.Box.new(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=USAGE_COLUMN_SPACING,
        )
        self.wide_usage_box = wide_usage_box
        wide_usage_box.set_valign(Gtk.Align.START)
        wide_usage_chart_slot = Adw.LayoutSlot.new("usage-chart")
        wide_usage_chart_slot.set_hexpand(True)
        wide_usage_box.append(wide_usage_chart_slot)
        wide_usage_overview_slot = Adw.LayoutSlot.new("usage-overview")
        wide_usage_overview_slot.set_hexpand(True)
        wide_usage_box.append(wide_usage_overview_slot)
        wide_usage_layout = Adw.Layout.new(wide_usage_box)
        wide_usage_layout.set_name("wide")

        self.usage_layout_view.add_layout(narrow_usage_layout)
        self.usage_layout_view.add_layout(wide_usage_layout)
        self.usage_layout_view.set_child("usage-chart", usage_chart_box)
        self.usage_layout_view.set_child("usage-overview", self.usage_overview_pane)
        self.usage_layout_view.set_layout_name("narrow")
        usage_page_box.prepend(self.usage_layout_view)

        self.price_state_stack = Gtk.Stack.new()
        self.price_state_stack.set_vexpand(True)
        self.price_state_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.price_state_stack.set_transition_duration(200)
        self.price_state_stack.add_named(scrolled_content, "content")
        self.price_state_stack.add_named(self._build_price_loading_page(), "loading")
        self.price_state_stack.add_named(self._build_price_empty_page(), "empty")
        self.price_state_stack.set_visible_child_name("loading")

        self.main_view_stack = Adw.ViewStack.new()
        self.main_view_stack.set_enable_transitions(True)
        self.main_view_stack.set_transition_duration(150)
        self.main_view_stack.add_titled_with_icon(
            self.price_state_stack,
            "prices",
            "Prices",
            "view-list-symbolic",
        )
        self.main_view_stack.add_titled_with_icon(plan_scroll, "plan", "Plan", "alarm-symbolic")
        self.main_view_stack.add_titled_with_icon(self.usage_state_stack, "usage", "Usage", "preferences-system-symbolic")

        view_switcher = Adw.ViewSwitcher.new()
        view_switcher.set_stack(self.main_view_stack)
        view_switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        view_switcher.set_halign(Gtk.Align.CENTER)
        view_switcher.set_margin_top(6)
        view_switcher.set_margin_bottom(6)
        root_vbox.append(view_switcher)
        root_vbox.append(self.main_view_stack)  # Replaces single-page content with adaptive sections.

        # Current price display card.
        self.price_card_stack = Gtk.Stack.new()
        self.price_card_stack.set_hhomogeneous(False)
        self.price_card_stack.set_vhomogeneous(False)
        self.price_card_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.price_card_stack.set_transition_duration(200)

        self.price_card = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.price_card.set_halign(Gtk.Align.CENTER)
        self.price_card.set_valign(Gtk.Align.START)
        self.price_card.set_vexpand(False)
        self.price_card.add_css_class("regular-price-card")

        self.price_card_title = Gtk.Label.new()
        self.price_card_title.add_css_class("regular-price-title")
        self.price_card_title.set_halign(Gtk.Align.CENTER)
        self.price_card_title.set_justify(Gtk.Justification.CENTER)
        self.price_card.append(self.price_card_title)

        self.price_card_description = Gtk.Label.new()
        self.price_card_description.add_css_class("regular-price-description")
        self.price_card_description.set_halign(Gtk.Align.CENTER)
        self.price_card_description.set_wrap(True)
        self.price_card_description.set_justify(Gtk.Justification.CENTER)
        self.price_card.append(self.price_card_description)

        self.price_card_stack.add_named(self.price_card, "regular")

        self.compact_price_box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.compact_price_box.set_halign(Gtk.Align.CENTER)
        self.compact_price_box.add_css_class("compact-price-card")

        self.compact_price_title = Gtk.Label.new()
        self.compact_price_title.add_css_class("compact-price-title")
        self.compact_price_box.append(self.compact_price_title)

        self.compact_price_description = Gtk.Label.new()
        self.compact_price_description.add_css_class("compact-price-description")
        self.compact_price_description.set_wrap(True)
        self.compact_price_description.set_justify(Gtk.Justification.CENTER)
        self.compact_price_box.append(self.compact_price_description)

        self.price_card_stack.add_named(self.compact_price_box, "compact")
        top_content_box.append(self.price_card_stack)
        self._render_price_summary()

        # Chart section with a styled background
        chart_box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        chart_box.add_css_class("chart-background")  # Apply new background style
        self.chart_box = chart_box

        self.chart_scroller = Gtk.ScrolledWindow.new()
        self.chart_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        self.chart_scroller.set_hexpand(True)
        self.chart_scroller.set_propagate_natural_height(True)

        self.price_chart = PriceChartWidget()
        self.price_chart.set_vexpand(True)
        self.chart_scroller.set_child(self.price_chart)
        self.price_chart.set_horizontal_adjustment(self.chart_scroller.get_hadjustment())
        chart_box.append(self.chart_scroller)

        self.price_chart_section = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.price_chart_section.append(chart_box)
        self.price_chart_section.append(bottom_content_box)
        overall_content_box.insert_child_after(self.price_chart_section, top_clamp)

        # Planning controls and results remain visible in their own workspace.
        self.plan_pane = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.plan_pane.set_valign(Gtk.Align.START)
        self.plan_result_group = Adw.PreferencesGroup()
        self.plan_result_group.set_title("Cheapest time")
        self.plan_result_group.set_description("The lowest average price for your selected duration.")

        self.plan_controls_group = Adw.PreferencesGroup()
        self.plan_controls_group.set_title("Plan a run")
        self.plan_controls_group.set_description(
            "Choose an appliance run time and compare the cheapest exact and timer-friendly windows."
        )
        self.plan_pane.append(self.plan_controls_group)
        self.plan_pane.append(self.plan_result_group)

        self.plan_timer_group = Adw.PreferencesGroup()
        self.plan_timer_group.set_title("Appliance timers")
        self.plan_pane.append(self.plan_timer_group)

        narrow_plan_box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        narrow_plan_box.set_valign(Gtk.Align.START)
        narrow_plan_pane_slot = Adw.LayoutSlot.new("plan-pane")
        narrow_plan_chart_slot = Adw.LayoutSlot.new("plan-chart")
        narrow_plan_box.append(narrow_plan_pane_slot)
        narrow_plan_box.append(narrow_plan_chart_slot)
        narrow_plan_layout = Adw.Layout.new(narrow_plan_box)
        narrow_plan_layout.set_name("narrow")

        wide_plan_box = Gtk.Box.new(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=PLAN_COLUMN_SPACING,
        )
        wide_plan_box.set_valign(Gtk.Align.START)
        wide_plan_chart_slot = Adw.LayoutSlot.new("plan-chart")
        wide_plan_chart_slot.set_hexpand(True)
        wide_plan_pane_slot = Adw.LayoutSlot.new("plan-pane")
        wide_plan_box.append(wide_plan_chart_slot)
        wide_plan_box.append(wide_plan_pane_slot)
        wide_plan_layout = Adw.Layout.new(wide_plan_box)
        wide_plan_layout.set_name("wide")

        self.plan_layout_view.add_layout(narrow_plan_layout)
        self.plan_layout_view.add_layout(wide_plan_layout)
        self.plan_layout_view.set_child("plan-chart", self.plan_chart_column)
        self.plan_layout_view.set_child("plan-pane", self.plan_pane)
        self.plan_layout_view.set_layout_name("narrow")

        # --- Duration input ---
        self.duration_row = Adw.ActionRow.new()
        self.duration_row.set_title("For how long?")
        self.duration_spin_button = CustomSpinButton(
            min_val=0.5,
            max_val=24,
            step=0.5,
            accessible_label="Duration",
        )
        self.duration_spin_button.set_value(
            self._clamp_float_setting("find-cheapest-duration-hours", 0.5, 24.0, 1.0)
        )
        self.duration_row.add_suffix(self.duration_spin_button)
        self._connect_signal(self.duration_spin_button, 'value-changed', self.on_find_cheapest_slot_triggered)
        self.plan_controls_group.add(self.duration_row)

        # --- Start within input ---
        self.start_within_row = Adw.ActionRow.new()
        self.start_within_row.set_title("In the next?")
        self.start_within_spin_button = CustomSpinButton(
            min_val=1,
            max_val=24,
            step=1,
            accessible_label="Search window",
        )
        self.start_within_spin_button.set_value(
            self._clamp_int_setting("find-cheapest-start-within-hours", 1, 24, 8)
        )
        self.start_within_row.add_suffix(self.start_within_spin_button)
        self._connect_signal(self.start_within_spin_button, 'value-changed', self.on_find_cheapest_slot_triggered)
        self.plan_controls_group.add(self.start_within_row)

        # --- Result summary ---
        self.best_slot_message_row = Adw.ActionRow.new()
        self.best_slot_message_row.set_title("Not enough data to find the cheapest time.")
        self.best_slot_message_row.set_selectable(False)
        self.best_slot_message_row.set_activatable(False)
        self.best_slot_message_row.add_css_class("dim-label")
        self.plan_result_group.add(self.best_slot_message_row)

        self.best_slot_result_row, self.best_slot_result_label = self._create_summary_value_row("Best window")
        self.plan_result_group.add(self.best_slot_result_row)
        self.average_price_row, self.average_price_label = self._create_summary_value_row("Average price")
        self.plan_result_group.add(self.average_price_row)

        self.comparison_message_row = Adw.ActionRow.new()
        self.comparison_message_row.set_title("Select a half-hour on the chart to compare another start time.")
        self.comparison_message_row.set_selectable(False)
        self.comparison_message_row.set_activatable(False)
        self.comparison_message_row.add_css_class("dim-label")
        self.plan_result_group.add(self.comparison_message_row)
        self.comparison_window_row, self.comparison_window_label = self._create_summary_value_row(
            "Selected start"
        )
        self.plan_result_group.add(self.comparison_window_row)
        self.comparison_price_row, self.comparison_price_label = self._create_summary_value_row(
            "Selected average"
        )
        self.plan_result_group.add(self.comparison_price_row)
        self.comparison_delta_row, self.comparison_delta_label = self._create_summary_value_row(
            "Compared with cheapest"
        )
        self.plan_result_group.add(self.comparison_delta_row)

        self.start_timer_row, self.timer_label = self._create_summary_value_row("Start in")
        self.plan_timer_group.add(self.start_timer_row)
        self.finish_timer_row, self.finish_time_label = self._create_summary_value_row("Finish in")
        self.plan_timer_group.add(self.finish_timer_row)

        self.best_slot_result_rows = [
            self.best_slot_result_row,
            self.average_price_row,
            self.start_timer_row,
            self.finish_timer_row,
        ]
        self.comparison_result_rows = [
            self.comparison_window_row,
            self.comparison_price_row,
            self.comparison_delta_row,
        ]
        self.best_slot_message_row.set_visible(True)
        self.plan_timer_group.set_visible(False)
        for row in self.best_slot_result_rows:
            row.set_visible(False)
        for row in self.comparison_result_rows:
            row.set_visible(False)
        # --- End of new section ---

        self.time_label = Gtk.Label.new()
        self.time_label.set_markup("<span size='small'>Last updated: Never</span>")
        self.time_label.set_halign(Gtk.Align.END)
        self.time_label.set_margin_top(4)
        bottom_content_box.append(self.time_label)

        # Status label for persistent error messages.
        self.status_label = Gtk.Label.new()
        self.status_label.set_halign(Gtk.Align.CENTER)
        self.status_label.add_css_class("error")  # Style with red text for errors.
        self.status_label.set_accessible_role(Gtk.AccessibleRole.STATUS)
        bottom_content_box.append(self.status_label)

        # Use Adw.ToastOverlay to display temporary messages, wrapping the entire content.
        self.toast_overlay = Adw.ToastOverlay.new()
        self.toast_overlay.set_child(root_vbox)  # The root_vbox (containing header and scrolled content) is the child.
        self.set_content(self.toast_overlay)  # Set the toast overlay as the main window content.
        self.main_view_stack.set_visible_child_name(
            self._initial_main_view or self._get_saved_main_view_name()
        )
        self._connect_signal(self.main_view_stack, "notify::visible-child-name", self.on_visible_tab_changed)
        self._queue_adaptive_layout()

    def _animations_enabled(self):
        settings = Gtk.Settings.get_default()
        return not settings or settings.get_property("gtk-enable-animations")

    def _fade_widget_in(self, widget, start_opacity=0.82, duration_ms=SUBTLE_ANIMATION_DURATION_MS):
        widget_id = id(widget)
        previous = self._fade_animation_sources.pop(widget_id, None)
        if previous:
            previous[0].remove_tick_callback(previous[1])
        if self._closed or not widget.get_mapped() or not self._animations_enabled():
            widget.set_opacity(1.0)
            return
        widget.set_opacity(start_opacity)
        start_time = None

        def tick(_widget, frame_clock):
            nonlocal start_time
            frame_time = frame_clock.get_frame_time()
            if start_time is None:
                start_time = frame_time
            progress = min(1.0, (frame_time - start_time) / (duration_ms * 1000))
            eased = 1 - (1 - progress) ** 2
            widget.set_opacity(start_opacity + (1.0 - start_opacity) * eased)
            if progress >= 1.0 or self._closed:
                widget.set_opacity(1.0)
                self._fade_animation_sources.pop(widget_id, None)
                return False
            return True

        self._fade_animation_sources[widget_id] = (widget, widget.add_tick_callback(tick))

    def _on_close_request(self, *_args):
        self._on_destroy()
        return False

    def _on_destroy(self, *_args):
        if self._closed:
            return
        self._closed = True
        self._fetch_generation += 1
        self._usage_analysis_generation += 1
        self._plan_generation += 1
        self._plan_queued = None
        self._usage_analysis_queued = False
        for name in ("_ui_update_timer_id", "_layout_refresh_id",
                     "_usage_loading_delay_id", "_plan_timer_id"):
            source = getattr(self, name, None)
            if source:
                GLib.source_remove(source)
                setattr(self, name, None)
        if self._clock_fd is not None:
            os.close(self._clock_fd)
            self._clock_fd = None
        for widget, callback in self._fade_animation_sources.values():
            widget.remove_tick_callback(callback)
        self._fade_animation_sources.clear()
        self.network_monitor.disconnect(self._network_handler_id)
        for source, handler in self._style_handlers:
            source.disconnect(handler)
        self._style_handlers.clear()
        for source, handler in self._signal_handlers:
            source.disconnect(handler)
        self._signal_handlers.clear()
        for area in self._draw_areas:
            area.set_draw_func(None)
        self._draw_areas.clear()
        for app, action in self._owned_actions:
            if app.lookup_action(action.get_name()) == action:
                app.remove_action(action.get_name())
        self._owned_actions.clear()
        self._usage_chart_surface = None

    def _build_usage_empty_page(self):
        clamp = Adw.Clamp.new()
        box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        box.set_margin_top(24)
        box.set_margin_bottom(24)
        box.set_margin_start(24)
        box.set_margin_end(24)
        clamp.set_child(box)

        artwork = Gtk.Picture.new_for_resource("/com/nedrichards/octopusagile/assets/setup-tour-illustration.png")
        artwork.set_hexpand(True)
        artwork.set_size_request(-1, 190)
        artwork.set_content_fit(Gtk.ContentFit.CONTAIN)
        artwork.set_accessible_role(Gtk.AccessibleRole.PRESENTATION)
        box.append(artwork)

        self.usage_empty_title = Gtk.Label.new("Usage history needs account access")
        self.usage_empty_title.add_css_class("title-1")
        self.usage_empty_title.set_wrap(True)
        self.usage_empty_title.set_xalign(0)
        box.append(self.usage_empty_title)

        self.usage_empty_description = Gtk.Label.new(
            "Add your Octopus API key and account number in Preferences to show usage history and spend. "
            "Manual tariff setup still works for prices."
        )
        self.usage_empty_description.add_css_class("body")
        self.usage_empty_description.add_css_class("dim-label")
        self.usage_empty_description.set_wrap(True)
        self.usage_empty_description.set_xalign(0)
        box.append(self.usage_empty_description)

        usage_empty_button = Gtk.Button.new_with_label("Open Preferences")
        usage_empty_button.add_css_class("suggested-action")
        usage_empty_button.set_halign(Gtk.Align.START)
        usage_empty_button.set_action_name("app.preferences")
        box.append(usage_empty_button)

        return clamp

    def _build_price_empty_page(self):
        page = Adw.StatusPage.new()
        page.set_vexpand(True)
        page.set_icon_name("network-error-symbolic")
        page.set_title("Prices unavailable")
        page.set_description(
            "There are no current or upcoming prices to show. The app will keep trying automatically."
        )

        self.price_empty_button = Gtk.Button.new_with_label("Try Again")
        self.price_empty_button.add_css_class("suggested-action")
        self.price_empty_button.set_halign(Gtk.Align.CENTER)
        self.price_empty_button.set_action_name("app.refresh")
        page.set_child(self.price_empty_button)

        self.price_empty_page = page
        return page

    def _build_price_loading_page(self):
        page = Adw.StatusPage.new()
        page.set_vexpand(True)
        page.set_icon_name("view-refresh-symbolic")
        page.set_title("Loading prices")
        page.set_description("Fetching current and upcoming tariff prices.")

        self.price_loading_spinner = Gtk.Spinner.new()
        self.price_loading_spinner.set_size_request(32, 32)
        self.price_loading_spinner.set_halign(Gtk.Align.CENTER)
        page.set_child(self.price_loading_spinner)

        return page

    def _build_usage_loading_page(self):
        clamp = Adw.Clamp.new()
        box = Gtk.Box.new(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.set_valign(Gtk.Align.CENTER)
        box.set_margin_top(24)
        box.set_margin_bottom(24)
        box.set_margin_start(24)
        box.set_margin_end(24)
        clamp.set_child(box)

        self.usage_loading_spinner = Gtk.Spinner.new()
        self.usage_loading_spinner.set_size_request(48, 48)
        self.usage_loading_spinner.set_halign(Gtk.Align.CENTER)
        box.append(self.usage_loading_spinner)

        self.usage_loading_title = Gtk.Label.new("Loading usage history")
        self.usage_loading_title.add_css_class("title-2")
        self.usage_loading_title.set_justify(Gtk.Justification.CENTER)
        self.usage_loading_title.set_wrap(True)
        box.append(self.usage_loading_title)

        self.usage_loading_description = Gtk.Label.new(
            "Fetching recent smart meter readings and matching them to your tariff. "
            "This can take a moment after the app has been closed for a while."
        )
        self.usage_loading_description.add_css_class("body")
        self.usage_loading_description.add_css_class("dim-label")
        self.usage_loading_description.set_justify(Gtk.Justification.CENTER)
        self.usage_loading_description.set_wrap(True)
        box.append(self.usage_loading_description)

        return clamp

    def on_window_width_changed(self, widget, _pspec):
        self._queue_adaptive_layout()

    def on_window_state_changed(self, widget, _pspec):
        self._queue_adaptive_layout()

    def _queue_adaptive_layout(self):
        if self._closed or self._layout_refresh_id is not None:
            return
        self._layout_refresh_id = GLib.idle_add(self._refresh_adaptive_layout)

    def _refresh_adaptive_layout(self):
        self._layout_refresh_id = None
        if self._closed:
            return False
        width = self.get_width() or self.settings.get_int("window-width")
        if width <= 0:
            return False

        self._apply_adaptive_layout(width)
        return False

    def _apply_adaptive_layout(self, width):
        compact = is_compact_width(width)
        height = self.get_height() or self.settings.get_int("window-height")
        price_summary_mode = get_price_summary_mode(width, height)
        margin = get_content_margin(width)
        plan_wide = is_plan_wide_layout(width)
        usage_wide = is_usage_wide_layout(width)
        usage_details_wide = is_usage_details_wide_layout(width)
        chart_slot_count = len(self.chart_prices) if self.chart_prices else DEFAULT_CHART_SLOTS
        plan_chart_width = get_plan_chart_width(width, margin)
        usage_chart_width = get_usage_chart_width(width, margin)
        usage_slot_count = (
            len(self.usage_chart_points)
            if self.usage_chart_points
            else DEFAULT_CHART_SLOTS
        )
        layout_signature = (
            compact,
            price_summary_mode,
            margin,
            plan_wide,
            usage_wide,
            usage_details_wide,
            get_chart_content_width(width, chart_slot_count),
            get_chart_height(width),
            is_compact_width(plan_chart_width),
            get_chart_content_width(plan_chart_width, chart_slot_count),
            get_chart_height(plan_chart_width),
            get_usage_chart_content_width(usage_chart_width, usage_slot_count),
            get_chart_height(usage_chart_width),
        )
        if layout_signature == self._adaptive_layout_signature:
            return

        self._adaptive_layout_signature = layout_signature
        self.is_compact_layout = compact

        self.overall_content_box.set_margin_top(margin)
        self.overall_content_box.set_margin_bottom(margin)
        self.overall_content_box.set_margin_start(margin)
        self.overall_content_box.set_margin_end(margin)
        self.usage_page_box.set_margin_top(margin)
        self.usage_page_box.set_margin_bottom(margin)
        self.usage_page_box.set_margin_start(margin)
        self.usage_page_box.set_margin_end(margin)
        self.plan_page_box.set_margin_top(margin)
        self.plan_page_box.set_margin_bottom(margin)
        self.plan_page_box.set_margin_start(margin)
        self.plan_page_box.set_margin_end(margin)
        self.usage_content_box.set_spacing(12 if compact else USAGE_COLUMN_SPACING)
        self.usage_clamp.set_margin_top(20 if compact else 28)

        chart_margin = max(8, margin - 2)
        self.price_chart_section.set_margin_top(chart_margin)
        self.price_chart_section.set_margin_bottom(chart_margin)
        self.price_chart_section.set_margin_start(chart_margin)
        self.price_chart_section.set_margin_end(chart_margin)
        self.usage_chart_box.set_margin_top(0)
        self.usage_chart_box.set_margin_bottom(0)
        self.usage_chart_box.set_margin_start(0)
        self.usage_chart_box.set_margin_end(0)
        switcher_padding = 8 if compact else 10
        for switcher in (self.usage_period_box, self.usage_chart_mode_box):
            switcher.set_margin_top(switcher_padding)
            switcher.set_margin_bottom(switcher_padding)
            switcher.set_margin_start(switcher_padding)
            switcher.set_margin_end(switcher_padding)
        usage_chart_compact = is_compact_width(usage_chart_width)
        self.usage_chart_toolbar.set_orientation(
            Gtk.Orientation.VERTICAL if usage_chart_compact else Gtk.Orientation.HORIZONTAL
        )
        self.usage_period_box.set_halign(
            Gtk.Align.START if usage_chart_compact else Gtk.Align.FILL
        )

        self.time_label.set_halign(Gtk.Align.CENTER if compact else Gtk.Align.END)
        self.time_label.set_margin_top(4)
        self.time_label.set_margin_end(0)
        self.usage_updated_label.set_halign(Gtk.Align.CENTER if compact else Gtk.Align.END)
        self.usage_updated_label.set_margin_end(0 if compact else 10)
        self.status_label.set_wrap(compact)

        self.plan_layout_view.set_layout_name("wide" if plan_wide else "narrow")
        self.plan_pane.set_size_request(PLAN_PANE_WIDTH if plan_wide else -1, -1)
        self.plan_pane.set_hexpand(not plan_wide)
        self.usage_layout_view.set_layout_name("wide" if usage_wide else "narrow")
        self.usage_details_layout_view.set_layout_name(
            "wide" if usage_details_wide else "narrow"
        )
        self.usage_clamp.set_maximum_size(get_usage_details_max_width(width))
        usage_top_row_height = (
            get_usage_top_row_height(usage_chart_width)
            if usage_wide and not usage_chart_compact
            else -1
        )
        self.wide_usage_box.set_size_request(-1, usage_top_row_height)
        self.usage_chart_box.set_size_request(-1, usage_top_row_height)
        self.usage_overview_pane.set_size_request(
            -1,
            usage_top_row_height,
        )
        self.usage_overview_pane.set_hexpand(usage_wide)
        self.usage_overview_pane.set_valign(
            Gtk.Align.FILL if usage_wide else Gtk.Align.START
        )
        self.usage_overview_pane.set_vexpand(usage_wide)
        self.usage_metrics.set_vexpand(usage_wide)

        self.price_chart.set_compact_mode(compact, width, chart_slot_count)
        self.plan_price_chart.set_compact_mode(
            is_compact_width(plan_chart_width),
            plan_chart_width,
            chart_slot_count,
        )
        self._set_usage_chart_layout(usage_chart_width)
        self._set_price_summary_mode(price_summary_mode)
        self.header_title_widget.set_visible(not compact)
        self.menu_button.set_tooltip_text("Menu" if compact else "Main Menu")

        # Resizing only changes the data horizon when the number of slots changes.
        if self.current_price_data and self._chart_slot_capacity != get_chart_slot_count(width):
            self.update_current_price()

    def on_chart_click(self, chart, index):
        if chart is not self.plan_price_chart or not (0 <= index < len(chart.prices)):
            return

        self.plan_comparison_start_time = chart.prices[index]['valid_from']
        self._update_plan_comparison()

    def _get_saved_main_view_name(self):
        saved_view = self.settings.get_string("selected-main-view")
        return saved_view if saved_view in MAIN_VIEW_NAMES else "prices"

    def on_visible_tab_changed(self, stack, _pspec):
        # Hidden stack pages retain their previous allocation. Re-evaluate from
        # the window after GTK has allocated the newly visible page at the
        # current maximized/restored size.
        self._queue_adaptive_layout()

        visible_page = stack.get_visible_child_name()
        if self._plan_timer_id:
            GLib.source_remove(self._plan_timer_id)
            self._plan_timer_id = None
        if visible_page in MAIN_VIEW_NAMES and not getattr(
            self,
            "_suppress_main_view_save",
            False,
        ):
            self.settings.set_string("selected-main-view", visible_page)
        if self._needs_setup():
            return
        if visible_page != "plan" and self.best_slot_start_time and self.best_slot_start_time < datetime.now(UTC):
            self._invalidate_plan()
        if visible_page == "usage":
            self._update_usage_insights()
            self.refresh_usage_history_background()
        elif visible_page == "plan":
            self.find_cheapest_slot(
                self.duration_spin_button.get_value(),
                self.start_within_spin_button.get_value_as_int(),
            )
        elif visible_page == "prices" and self.best_slot_start_time:
            self._scroll_chart_to_time(self.best_slot_start_time)

    def show_main_view(self, view_name):
        """Show a workspace for this window without replacing the saved default."""
        if view_name not in MAIN_VIEW_NAMES:
            return

        self._suppress_main_view_save = True
        self.main_view_stack.set_visible_child_name(view_name)
        self._suppress_main_view_save = False

    def on_usage_graph_mode_toggled(self, button, mode):
        if not button.get_active():
            return

        self.usage_graph_mode = mode
        if self._usage_dashboard_insight is not None:
            self._update_usage_chart_series(
                self._usage_dashboard_insight,
                self._usage_daily_costs,
            )
        else:
            self._update_usage_insights()

    def on_usage_period_changed(self, dropdown, _pspec):
        mode = ("recent", "12-months", "24-months", "5-years")[dropdown.get_selected()]
        self.usage_period_mode = mode
        seasonal = mode != "recent"
        self.usage_energy_cost_button.set_sensitive(
            not seasonal and bool(self._usage_dashboard_insight and self._usage_dashboard_insight["has_complete_costs"])
        )
        self.usage_total_cost_button.set_sensitive(
            not seasonal and bool(self._usage_dashboard_insight and self._usage_dashboard_insight["has_complete_costs"])
        )
        if seasonal and self.usage_graph_mode != "kwh":
            self.usage_graph_mode = "kwh"
            self.usage_kwh_button.set_active(True)
        if self._usage_dashboard_insight is not None:
            self._update_usage_overview(self._usage_dashboard_insight)
            self._update_usage_chart_series(
                self._usage_dashboard_insight,
                self._usage_daily_costs,
            )

    def _update_find_cheapest_settings(self):
        self.settings.set_double("find-cheapest-duration-hours", self.duration_spin_button.get_value())
        self.settings.set_int("find-cheapest-start-within-hours", self.start_within_spin_button.get_value_as_int())

    def on_refresh_clicked(self, *args):
        """
        Handles the refresh button click, initiating data fetch and disabling buttons.
        This action forces a cache bypass.
        """
        self.header_refresh_button.set_sensitive(False)
        if self.main_view_stack.get_visible_child_name() == "usage":
            self._refresh_button_waiting_for_usage = True
            if not self.refresh_usage_history_background(force=True):
                self._refresh_button_waiting_for_usage = False
                self.header_refresh_button.set_sensitive(True)
            return

        self.refresh_price(force=True)

    def on_find_cheapest_slot_triggered(self, spin_button):
        self._update_find_cheapest_settings()
        if self.main_view_stack.get_visible_child_name() != "plan":
            return

        self.find_cheapest_slot(
            self.duration_spin_button.get_value(),
            self.start_within_spin_button.get_value_as_int(),
        )

    def find_cheapest_slot(self, duration_hours, start_within_hours):
        if self._closed:
            return
        now = datetime.now(UTC)
        if self.plan_comparison_start_time is not None and self.plan_comparison_start_time + timedelta(minutes=30) <= now:
            self.plan_comparison_start_time = None
        prices = tuple(self.all_prices)
        signature = (duration_hours, start_within_hours, now.replace(microsecond=0), self.plan_comparison_start_time,
                     self._get_price_data_signature(prices))
        if prices and self.is_active() and self._plan_timer_id is None and self.main_view_stack.get_visible_child_name() == "plan":
            self._plan_timer_id = GLib.timeout_add_seconds(60, self._refresh_visible_plan)
        if signature == self._plan_input_signature:
            return
        self._plan_input_signature = signature
        self._plan_generation += 1
        request = (self._plan_generation, prices, now, duration_hours, start_within_hours,
                   self.plan_comparison_start_time)
        if self._plan_in_progress:
            self._plan_queued = request
            return
        self._start_plan_calculation(request)

    def _refresh_visible_plan(self):
        if (self._closed or not self.is_active() or not self.is_visible() or not self.all_prices
                or self.main_view_stack.get_visible_child_name() != "plan"):
            self._plan_timer_id = None
            return False
        self._update_plan_comparison()
        return True

    def _start_plan_calculation(self, request):
        self._plan_in_progress = True
        threading.Thread(target=self._calculate_plan_background, args=request, daemon=True).start()

    def _calculate_plan_background(self, generation, prices, now, duration_hours, start_within_hours, comparison_start):
        try:
            presentation, comparison = self._build_plan_presentation(
                prices, now, duration_hours, start_within_hours, comparison_start,
            )
        except Exception:
            logger.exception("Unable to calculate appliance plan")
            presentation, comparison = None, None
        GLib.idle_add(self._finish_plan_calculation, generation, presentation, comparison, comparison_start)

    @staticmethod
    def _build_plan_presentation(prices, now, duration_hours, start_within_hours, comparison_start):
        prices = ordered_prices(prices)
        cheapest_slot = calculate_cheapest_slot(
            prices,
            now,
            duration_hours,
            start_within_hours,
        )
        start_timer_slot = calculate_cheapest_timer_slot(
            prices,
            now,
            duration_hours,
            start_within_hours,
            "start",
        )
        finish_timer_slot = calculate_cheapest_timer_slot(
            prices,
            now,
            duration_hours,
            start_within_hours,
            "finish",
        )
        presentation = build_find_cheapest_presentation(
            cheapest_slot,
            start_timer_slot,
            finish_timer_slot,
            duration_hours,
            now,
        )

        if presentation:
            presentation["average_price_gbp"] = cheapest_slot["average_price_gbp"]
        comparison = None
        if presentation and comparison_start is not None and comparison_start + timedelta(minutes=30) > now:
            slot = build_fixed_start_price_window(prices, max(now, comparison_start), duration_hours)
            comparison = build_fixed_start_presentation(slot, cheapest_slot["average_price_gbp"], now)
        return presentation, comparison

    def _finish_plan_calculation(self, generation, presentation, comparison, comparison_start):
        self._plan_in_progress = False
        if self._closed:
            return False
        if generation == self._plan_generation:
            self._apply_plan_presentation(presentation, comparison, comparison_start)
        if self._plan_queued is not None:
            request = self._plan_queued
            self._plan_queued = None
            self._start_plan_calculation(request)
        return False

    def _apply_plan_presentation(self, presentation, comparison, comparison_start):
        if not presentation:
            self.price_chart.set_highlight_range(None, None)
            self.plan_price_chart.set_highlight_range(None, None)
            was_visible = self.best_slot_message_row.get_visible()
            self.best_slot_start_time = None
            self.best_slot_end_time = None
            self.best_slot_average_price = None
            self.best_slot_message_row.set_visible(True)
            for row in self.best_slot_result_rows:
                row.set_visible(False)
            self.plan_timer_group.set_visible(False)
            if not was_visible:
                self._fade_widget_in(self.best_slot_message_row, start_opacity=0.88)
            self._clear_plan_comparison()
            return

        was_visible = self.best_slot_result_row.get_visible()
        best_slot_start_time = presentation["highlight_start"]
        best_slot_end_time = presentation["highlight_end"]
        self.price_chart.set_highlight_range(
            best_slot_start_time,
            best_slot_end_time,
            presentation["highlight_label"],
        )
        self.plan_price_chart.set_highlight_range(
            best_slot_start_time,
            best_slot_end_time,
            presentation["highlight_label"],
        )
        if comparison_start is None and (not was_visible or self.best_slot_start_time != best_slot_start_time) and not self.plan_price_chart.has_focus():
            self._scroll_chart_to_time(best_slot_start_time)

        self.best_slot_result_label.set_text(presentation["best_window_text"])
        self.timer_label.set_text(presentation["start_timer_text"])
        self.finish_time_label.set_text(presentation["finish_timer_text"])
        self.average_price_label.set_text(presentation["average_price_text"])
        self.start_timer_row.set_subtitle(presentation["start_timer_detail"])
        self.finish_timer_row.set_subtitle(presentation["finish_timer_detail"])

        self.best_slot_message_row.set_visible(False)
        for row in self.best_slot_result_rows:
            row.set_visible(True)
        self.plan_timer_group.set_visible(True)
        if not was_visible:
            self._fade_widget_in(self.best_slot_result_row, start_opacity=0.88)

        self.best_slot_start_time = best_slot_start_time.astimezone(UK_TIMEZONE)
        self.best_slot_end_time = best_slot_end_time.astimezone(UK_TIMEZONE)
        self.best_slot_average_price = presentation["average_price_gbp"]
        self._apply_plan_comparison(comparison, comparison_start)

    def _update_plan_comparison(self):
        self.find_cheapest_slot(
            self.duration_spin_button.get_value(),
            self.start_within_spin_button.get_value_as_int(),
        )

    def _apply_plan_comparison(self, presentation, comparison_start):
        if comparison_start is None or self.best_slot_average_price is None:
            self._clear_plan_comparison(show_instruction=True)
            return
        if not presentation:
            self._clear_plan_comparison(message="Not enough price data for a run starting here.")
            return

        self.plan_price_chart.set_comparison_range(
            presentation["highlight_start"],
            presentation["highlight_end"],
        )
        self.comparison_window_label.set_text(presentation["window_text"])
        self.comparison_price_label.set_text(presentation["average_price_text"])
        self.comparison_delta_label.set_text(presentation["comparison_text"])
        self.comparison_message_row.set_visible(False)
        for row in self.comparison_result_rows:
            row.set_visible(True)

    def _clear_plan_comparison(self, message=None, show_instruction=False):
        self.plan_price_chart.set_comparison_range(None, None)
        for row in self.comparison_result_rows:
            row.set_visible(False)

        if show_instruction:
            message = "Select a half-hour on the chart to compare another start time."
        self.comparison_message_row.set_title(message or "")
        self.comparison_message_row.set_visible(bool(message))

    def _scroll_chart_to_time(self, target_time):
        target_index = self._find_chart_index_for_time(target_time)
        if target_index is None:
            return

        GLib.idle_add(self._scroll_chart_to_index, target_index, self.price_chart, self.chart_scroller)
        GLib.idle_add(
            self._scroll_chart_to_index,
            target_index,
            self.plan_price_chart,
            self.plan_chart_scroller,
        )

    def _find_chart_index_for_time(self, target_time):
        for index, price in enumerate(self.chart_prices):
            if price['valid_from'] <= target_time < price['valid_to']:
                return index

        for index, price in enumerate(self.chart_prices):
            if price['valid_from'] >= target_time:
                return index

        return None

    def _scroll_chart_to_index(self, target_index, chart, scroller):
        target_x = chart.get_bar_start_x(target_index)
        if target_x is None:
            return False

        adjustment = scroller.get_hadjustment()
        if adjustment is None:
            return False

        scroll_value = get_chart_scroll_value(
            adjustment.get_value(),
            adjustment.get_page_size(),
            adjustment.get_upper(),
            target_x,
        )
        adjustment.set_value(scroll_value)
        return False

    def refresh_price(self, force=False):
        """
        Initiates the price data fetching process in a separate thread.
        Sets the UI to a loading state.
        """
        setup_issue = self._get_price_setup_issue()
        self._price_blocked = bool(setup_issue)
        if setup_issue:
            title, description = setup_issue
            self._show_price_setup_issue(title, description)
            return False

        if self.price_refresh_in_progress:
            if force:
                self._fetch_generation += 1
                self._price_refresh_queued = True
                self._queued_price_refresh_force = True
            return False

        self._fetch_generation += 1
        request_id = self._fetch_generation
        self.price_refresh_in_progress = True

        if self.current_price_data is None and not self.chart_prices:
            self._set_price_loading_state()

        current_title = (
            format_unit_price_gbp(self.current_price_data['price_gbp'])
            if self.current_price_data
            else "Loading..."
        )
        self._set_price_summary(
            current_title,
            "Fetching the latest prices...",
            compact_description="Refreshing prices...",
            css_class=None,
        )

        thread = threading.Thread(
            target=self.fetch_price_data,
            kwargs={'force': force, 'request_id': request_id, 'identity': self._price_identity}
        )
        thread.daemon = True
        thread.start()
        return True

    def _finish_price_refresh(self, request_id, outcome="complete"):
        if getattr(self, "_closed", False):
            return False
        is_current = self._is_current_fetch(request_id)
        self.price_refresh_in_progress = False
        if self._price_refresh_queued:
            force = self._queued_price_refresh_force
            self._price_refresh_queued = False
            self._queued_price_refresh_force = False
            self.refresh_price(force=force)
            return False

        if is_current:
            # A request started before publication can finish after the release
            # deadline. Do not advance to tomorrow with yesterday’s horizon.
            if (outcome == "complete" and self._price_synced_at
                    and next_price_release_check(self._price_synced_at) <= datetime.now(UTC)):
                outcome = "incomplete"
            self._schedule_price_refresh_after_result(outcome)
            self.schedule_next_ui_update()
        return False

    def _is_current_fetch(self, request_id):
        return not getattr(self, "_closed", False) and request_id == self._fetch_generation

    def _apply_processed_prices(self, processed_prices, request_id, synced_at=None, incomplete=False):
        if not self._is_current_fetch(request_id):
            return False

        if incomplete:
            now = datetime.now(UTC)
            by_start = {p["valid_from"]: p for p in self.all_prices if p["valid_to"] > now}
            by_start.update((p["valid_from"], p) for p in processed_prices)
            processed_prices = [by_start[start] for start in sorted(by_start)]
        if self.main_view_stack.get_visible_child_name() != "plan" and processed_prices != self.all_prices:
            self._invalidate_plan()
        self._price_blocked = False
        self.all_prices = processed_prices
        if synced_at is not None:
            self._price_synced_at = synced_at
        self.update_current_price()
        return False

    def _show_error_if_current(self, error_message, request_id, preserve_current=False):
        if not self._is_current_fetch(request_id):
            return False

        if preserve_current:
            self.update_current_price()
            if self.current_price_data is not None:
                self.status_label.set_text(
                    f"{error_message} Existing prices remain available while the app retries."
                )
            return False

        self._invalidate_prices()
        self._price_blocked = True
        self.show_error(error_message)
        return False

    def fetch_price_data(self, force=False, request_id=None, identity=None):
        """
        Fetches and processes electricity price data from the Octopus Energy API.
        """
        outcome = "permanent-error"
        synced_at = None
        try:
            selected_tariff_code, tariff_type, _region = identity
            api_key = get_api_key() if tariff_type == "INTELLIGENT" else None
            if tariff_type == "INTELLIGENT" and not api_key:
                GLib.idle_add(self._show_price_setup_issue_if_current, "API Key Required",
                              "Add your Intelligent Go API key in setup or Preferences.", request_id)
                return
            product_code = extract_product_code(selected_tariff_code)

            now = datetime.now(UTC)
            rates_cache_key = "dated_" + build_rates_cache_key(selected_tariff_code, now)

            raw_rates = None
            if not force:
                cached_data, cache_mtime_ts = self.cache_manager.get(rates_cache_key)
                cached_data = normalize_forecast(cached_data) if isinstance(cached_data, list) else []
                if cached_data and cache_mtime_ts:
                    cache_mtime = datetime.fromtimestamp(cache_mtime_ts, tz=UTC)
                    if not is_rates_cache_stale(cache_mtime, now, cached_data, tariff_type):
                        logger.debug("Rates data loaded from cache.")
                        raw_rates = cached_data
                        synced_at = cache_mtime
                        outcome = "complete"
                    else:
                        if not self.all_prices:
                            self._process_and_set_prices(cached_data, request_id, cache_mtime)
                        logger.debug("Stale cache, will refetch.")

            if not raw_rates:
                if force:
                    logger.debug("Forced refresh requested. Fetching new data from API.")
                else:
                    logger.debug("Fetching new data from API.")
                rates_url = f"https://api.octopus.energy/v1/products/{product_code}/electricity-tariffs/{selected_tariff_code}/standard-unit-rates/"

                # Use basic auth for intelligent go if API key is provided
                auth = None
                if api_key:
                    from requests.auth import HTTPBasicAuth
                    auth = HTTPBasicAuth(api_key, '')

                period_from, period_to = get_price_request_period(now)
                response = requests.get(
                    rates_url,
                    params={
                        'period_from': self._format_octopus_datetime(period_from),
                        'period_to': self._format_octopus_datetime(period_to),
                        'page_size': 100,
                    },
                    timeout=10,
                    auth=auth,
                )
                if self._handle_tariff_fetch_error(response, request_id):
                    return

                if self._is_dual_register_response(response):
                    raw_rates = self._fetch_dual_register_rates(product_code, selected_tariff_code, now, auth)
                else:
                    response.raise_for_status()
                    data = response.json()
                    records = data.get("results", [])
                    if data.get("next"):
                        records.extend(fetch_pages(data["next"], api_key=api_key))
                    raw_rates = records
                if tariff_type == "AGILE":
                    raw_rates = normalize_forecast(raw_rates)
                    raw_rates = [r for r in raw_rates if period_from <= datetime.fromisoformat(r["valid_from"]) < period_to]
                else:
                    raw_rates = normalize_forecast(raw_rates, (period_from, period_to))
                synced_at = now
                outcome = (
                    "complete"
                    if rates_cover_expected_horizon(raw_rates, now, tariff_type)
                    else "incomplete"
                )
                if outcome == "complete":
                    self.cache_manager.set(rates_cache_key, raw_rates)

            if not self._is_current_fetch(request_id):
                return

            if raw_rates:
                self._process_and_set_prices(raw_rates, request_id, synced_at, incomplete=outcome == "incomplete")
            else:
                outcome = "retryable-error"
                GLib.idle_add(
                    self._show_error_if_current,
                    "No price data is currently available from the API.",
                    request_id,
                    True,
                )

        except (requests.exceptions.RequestException, OctopusApiError, ValueError, TypeError, AttributeError) as e:
            status_code = getattr(getattr(e, "response", None), "status_code", None)
            outcome = (
                "retryable-error"
                if status_code is None or status_code in {408, 429} or status_code >= 500
                else "permanent-error"
            )
            GLib.idle_add(
                self._show_error_if_current,
                f"Network error: {type(e).__name__}",
                request_id,
                outcome == "retryable-error",
            )
        except Exception:
            logger.exception("Unexpected price refresh failure")
            GLib.idle_add(self._show_error_if_current, "An unexpected error occurred.", request_id)
        finally:
            GLib.idle_add(self._finish_price_refresh, request_id, outcome)

    def _handle_tariff_fetch_error(self, response, request_id):
        if response.status_code == 400 and self._is_dual_register_response(response):
            return False
        if response.status_code == 400:
            detail = self._get_response_detail(response)
            GLib.idle_add(
                self._show_error_if_current,
                detail or "The tariff API rejected the price data request.",
                request_id,
            )
            return True
        if response.status_code == 401:
            GLib.idle_add(
                self._show_error_if_current,
                "The API key was rejected. Check the key in setup or Preferences.",
                request_id,
            )
            return True
        if response.status_code == 403:
            GLib.idle_add(
                self._show_error_if_current,
                "This tariff requires account access. Check your API key or choose another tariff.",
                request_id,
            )
            return True
        if response.status_code == 404:
            GLib.idle_add(
                self._show_error_if_current,
                "The selected tariff code was not found. Choose your tariff again in setup.",
                request_id,
            )
            return True
        return False

    @staticmethod
    def _is_dual_register_response(response):
        if response.status_code != 400:
            return False
        detail = MainWindow._get_response_detail(response)
        return "day and night rates" in detail.lower()

    @staticmethod
    def _get_response_detail(response):
        try:
            payload = response.json()
        except ValueError:
            return ""
        if not isinstance(payload, dict):
            return ""
        detail = payload.get("detail", "")
        return detail if isinstance(detail, str) else ""

    def _fetch_dual_register_rates(self, product_code, tariff_code, now, auth):
        start, end = get_price_request_period(now)
        registers = []
        for endpoint in ("day-unit-rates", "night-unit-rates"):
            url = f"https://api.octopus.energy/v1/products/{product_code}/electricity-tariffs/{tariff_code}/{endpoint}/"
            url += f"?period_from={self._format_octopus_datetime(start)}&period_to={self._format_octopus_datetime(end)}&page_size=1500"
            registers.append(list(fetch_pages(url, api_key=auth.username if auth else None)))
        return build_dual_register_price_windows(*registers, start, end)

    @staticmethod
    def _format_octopus_datetime(value):
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _get_price_setup_issue(self):
        tariff_code = self.settings.get_string("selected-tariff-code")
        tariff_type = self.settings.get_string("selected-tariff-type")

        if not self.settings.get_boolean("setup-completed"):
            return (
                "Setup Required",
                "Complete setup to start seeing electricity prices.",
            )

        if not tariff_code:
            return (
                "Choose a Tariff",
                "No tariff is selected. Open setup and choose your tariff manually or connect your account.",
            )

        inferred_type = infer_tariff_type_from_code(tariff_code)
        if not inferred_type:
            return "Unsupported tariff", "Choose a supported import tariff in Preferences."
        if tariff_type != inferred_type:
            return (
                "Check Tariff Settings",
                f"The selected tariff looks like {self._tariff_type_label(inferred_type)}, but the app is set to {self._tariff_type_label(tariff_type)}. Choose the tariff again in setup.",
            )

        return None

    def _show_price_setup_issue(self, title, description):
        if self.all_prices:
            self._invalidate_prices()
        self._price_blocked = True
        self._set_price_summary(
            title,
            description,
            compact_description=description,
            css_class=None,
        )
        self.status_label.set_text(description)
        needs_setup = self._needs_setup()
        self._set_price_empty_state(
            title,
            description,
            button_label="Open Setup" if needs_setup else "Open Preferences",
            action_name="app.setup" if needs_setup else "app.preferences",
        )
        self.header_refresh_button.set_sensitive(True)
        if needs_setup:
            self.present_setup_window()
        return False

    def _show_price_setup_issue_if_current(self, title, description, request_id):
        if self._is_current_fetch(request_id):
            self._show_price_setup_issue(title, description)
        return False

    @staticmethod
    def _tariff_type_label(tariff_type):
        return {
            "AGILE": "Agile",
            "GO": "Go",
            "INTELLIGENT": "Intelligent Go",
        }.get(tariff_type, "an unknown tariff type")

    def _process_and_set_prices(self, raw_rates, request_id, synced_at=None, *, incomplete=False):
        """
        Processes raw price data by converting dates and prices, then updates the main price list.
        This centralized processing improves performance by avoiding redundant conversions.
        """
        processed_prices = [
            {"valid_from": datetime.fromisoformat(rate["valid_from"]),
             "valid_to": datetime.fromisoformat(rate["valid_to"]),
             "price_gbp": rate["value_inc_vat"] / 100}
            for rate in raw_rates
        ]
        GLib.idle_add(self._apply_processed_prices, processed_prices, request_id, synced_at, incomplete)

    def update_current_price(self):
        """
        Finds the current price from the pre-processed list and updates the UI.
        """
        if getattr(self, "_price_blocked", False):
            return
        if not self.all_prices:
            self._show_current_price_unavailable(
                "No price data is currently available. The app will retry automatically.",
            )
            return

        now_utc = datetime.now(UTC)
        current_rate = None
        for rate in self.all_prices:
            if rate['valid_from'] <= now_utc < rate['valid_to']:
                current_rate = rate
                break

        if current_rate:
            display_from = current_rate['valid_from']
            chart_slot_count = get_chart_slot_count(
                self.get_width() or self.settings.get_int("window-width")
            )
            display_to = display_from + timedelta(minutes=30 * chart_slot_count)
            self._chart_slot_capacity = chart_slot_count
            self.chart_prices = [p for p in self.all_prices if display_from <= p['valid_from'] < display_to]

            current_index_in_chart = 0  # Current price is always the first in the chart view
            self.update_display(current_rate, self.chart_prices, current_index_in_chart)
        else:
            chart_slot_count = get_chart_slot_count(
                self.get_width() or self.settings.get_int("window-width")
            )
            self._chart_slot_capacity = chart_slot_count
            display_to = now_utc + timedelta(minutes=30 * chart_slot_count)
            self.chart_prices = [price for price in self.all_prices if now_utc < price["valid_from"] < display_to]
            self._show_current_price_unavailable(
                "No rate covers the current half-hour. The app will retry automatically.",
                self.chart_prices,
            )

    def _show_current_price_unavailable(self, message, chart_prices=None):
        self.current_price_data = None
        self._set_price_summary(
            "Current price unavailable",
            "Waiting for current tariff data.",
            compact_description="Waiting for tariff data.",
            css_class=None,
        )
        self._set_last_updated_label(self.time_label, self._price_synced_at)
        chart_prices = chart_prices or []
        self._update_price_charts(chart_prices, -1)
        if chart_prices:
            self._set_price_content_state()
        else:
            self._set_price_empty_state(
                "Prices unavailable",
                message,
            )
        if self.main_view_stack.get_visible_child_name() == "plan":
            self.find_cheapest_slot(
                self.duration_spin_button.get_value(),
                self.start_within_spin_button.get_value_as_int(),
            )
        self.status_label.set_text(message)
        self.header_refresh_button.set_sensitive(True)

    def update_display(self, current_rate, chart_prices, current_index):
        """
        Updates the UI with the processed price data.
        """
        self.current_price_data = current_rate
        price_pounds = current_rate['price_gbp']
        price_band = get_price_band(price_pounds)

        if price_band == PRICE_BAND_NEGATIVE:
            status = "Negative (you get paid to use electricity!)"
        else:
            status = price_band.title()
        css_class = f"price-{price_band}"

        self._set_price_summary(
            format_unit_price_gbp(price_pounds),
            f"The current price is {status}",
            compact_description="",
            css_class=css_class,
        )
        self._set_last_updated_label(self.time_label, self._price_synced_at)
        self._set_price_content_state()
        self._update_price_charts(chart_prices, current_index)
        if self.main_view_stack.get_visible_child_name() == "plan":
            self.find_cheapest_slot(
                self.duration_spin_button.get_value(),
                self.start_within_spin_button.get_value_as_int(),
            )
        chart_signature = tuple(
            (price["valid_from"], price["price_gbp"])
            for price in chart_prices
        )
        if chart_signature != self._price_chart_signature:
            self._fade_widget_in(self.chart_scroller)
            self._price_chart_signature = chart_signature
        self.status_label.set_text("")
        self._refresh_usage_estimate()
        self.header_refresh_button.set_sensitive(True)

    def _update_price_charts(self, chart_prices, current_index):
        self.price_chart.set_compact_mode(
            is_compact_width(self.get_width()),
            self.get_width() or self.settings.get_int("window-width"),
            len(chart_prices),
        )
        self.price_chart.set_prices(chart_prices, current_index)
        plan_chart_width = get_plan_chart_width(
            self.get_width() or self.settings.get_int("window-width"),
            get_content_margin(self.get_width() or self.settings.get_int("window-width")),
        )
        self.plan_price_chart.set_compact_mode(
            is_compact_width(plan_chart_width),
            plan_chart_width,
            len(chart_prices),
        )
        self.plan_price_chart.set_prices(chart_prices, current_index)

    def show_error(self, error_message):
        """
        Displays an error state in the UI.
        """
        self._set_price_summary(
            "Error",
            "Could not fetch price data.",
            compact_description="Could not fetch price data.",
            css_class=None,
        )
        self.status_label.set_text(error_message)
        if not self.all_prices:
            self._set_price_empty_state(
                "Prices could not load",
                error_message,
            )
        self.toast_overlay.add_toast(Adw.Toast.new(f"Error: {error_message}"))
        self.header_refresh_button.set_sensitive(True)

    def _set_price_summary(self, title, description, compact_description=None, css_class=None):
        self.price_summary_title = title
        self.price_summary_description = description
        self.price_summary_compact_description = (
            compact_description if compact_description is not None else description
        )
        self.price_summary_css_class = css_class
        self._render_price_summary(animate=True)

    def _set_price_summary_mode(self, mode):
        self.price_summary_mode = mode
        self._render_price_summary()

    def _render_price_summary(self, animate=False):
        self.price_card_title.set_text(self.price_summary_title)
        self.price_card_description.set_text(self.price_summary_description)
        self.price_card_description.set_visible(bool(self.price_summary_description))

        self.compact_price_title.set_markup(
            markup(t"<span size='xx-large' weight='bold'>{self.price_summary_title}</span>")
        )
        self.compact_price_description.set_text(self.price_summary_compact_description)
        self.compact_price_description.set_visible(bool(self.price_summary_compact_description))

        self._apply_price_summary_classes()
        self.price_card_stack.set_visible_child_name(self.price_summary_mode)
        self._queue_price_summary_refresh()
        if animate:
            self._fade_widget_in(self.price_card_stack)

    def _refresh_usage_estimate(self):
        insight = self._usage_dashboard_insight
        if ((self._usage_analysis_in_progress or (insight and not insight["has_complete_costs"]))
                and self.main_view_stack.get_visible_child_name() == "usage"):
            self._update_usage_insights()

    def _update_usage_insights(self):
        if self._closed:
            return
        self._usage_analysis_generation += 1
        if self._usage_analysis_in_progress:
            self._usage_analysis_queued = True
            return
        account = self.settings.get_string("octopus-account-number").strip()
        if not account:
            self._apply_usage_dashboard_result(self._usage_analysis_generation, "", {"state": "account-required"})
            return
        self._usage_analysis_in_progress = True
        thread = threading.Thread(
            target=self._load_usage_dashboard_background,
            args=(
                self._usage_analysis_generation,
                account,
                self.settings.get_string("selected-tariff-code"),
                tuple(self.all_prices),
                self._usage_insights_input_signature,
                self._usage_dashboard_insight,
            ),
            daemon=True,
        )
        thread.start()

    def _load_usage_dashboard_background(
        self, generation, account_number, tariff_code, prices, previous_signature, previous_insight=None,
    ):
        result = {"state": "empty"}
        try:
            try:
                # Credential changes clear the previous dashboard before a new worker starts.
                has_key = previous_insight is not None or bool(get_api_key(raise_on_error=True))
            except GLib.Error:
                result["state"] = "keyring-error"
                GLib.idle_add(self._apply_usage_dashboard_result, generation, tariff_code, result)
                return
            if not has_key:
                result["state"] = "key-required"
            else:
                cached_data, cache_mtime = self._get_usage_cache(f"octopus_usage_{account_number}")
                if cached_data and "samples" in cached_data:
                    signature = (account_number, cache_mtime, cached_data.get("synced_at"))
                    reuse = previous_insight is not None and previous_signature and signature == previous_signature[:3]
                    complete = get_complete_daily_costs(cached_data["daily_costs"], cached_data.get("synced_at"))
                    standing = avg_price = None
                    if not complete and prices and tariff_code:
                        records, _ = self.cache_manager.get(f"octopus_standing_charge_{tariff_code}")
                        standing = current_rate_record([records], datetime.now(UTC))
                        avg_price = sum(p["price_gbp"] for p in prices) / len(prices)
                        signature += (tariff_code, avg_price, standing)
                    if signature == previous_signature:
                        result["state"] = "unchanged"
                    else:
                        checked_days = cached_data.get("repair_checked_days", {})
                        daily_costs = [dict(day, last_checked=checked_days.get(day.get("date")))
                                       for day in cached_data.get("daily_costs", [])]
                        synced_at = cached_data.get("synced_at")
                        if reuse:
                            insight = previous_insight
                        else:
                            insight = build_usage_dashboard_data(
                                cached_data.get("samples", []), synced_at, daily_costs,
                                cached_data.get("daily_usage_archive", []),
                            )
                            insight["complete_cost_count"] = len(complete)
                            insight["has_complete_costs"] = bool(complete)
                            insight["chart_series"] = {
                                (period, mode): get_usage_chart_series(insight, daily_costs, period, mode)
                                for period, modes in (("recent", ("kwh", "energy_cost_gbp", "total_cost_gbp")),
                                                      ("12-months", ("kwh",)), ("24-months", ("kwh",)),
                                                      ("5-years", ("kwh",)))
                                for mode in modes
                            }
                        insight = add_usage_cost_insights(
                            insight, synced_at, daily_costs, avg_price,
                            float(standing["value_inc_vat"]) / 100 if standing else None,
                        )
                        result = {"state": "ready", "signature": signature, "insight": insight, "reuse": reuse,
                                  "daily_costs": daily_costs, "synced_at": synced_at,
                                  "standing_missing": not standing and avg_price is not None}
        except Exception:
            logger.exception("Unable to analyse usage history")
            result["state"] = "error"
        GLib.idle_add(self._apply_usage_dashboard_result, generation, tariff_code, result)

    def _apply_usage_dashboard_result(self, generation, tariff_code, result):
        self._usage_analysis_in_progress = False
        if self._closed:
            return False
        if generation == self._usage_analysis_generation:
            state = result["state"]
            if state == "ready":
                self._usage_insights_input_signature = result["signature"]
                self._set_usage_content_state()
                self._set_usage_updated_label(result["synced_at"])
                if self.usage_refresh_in_progress:
                    self._set_usage_refreshing_label()
                if result["reuse"]:
                    self._usage_dashboard_insight = result["insight"]
                    self._update_spend_labels(result["insight"])
                else:
                    self._finish_usage_dashboard_analysis(
                        generation, result["signature"], result["insight"],
                        result["daily_costs"], result["synced_at"],
                    )
                if result["standing_missing"]:
                    self._refresh_standing_charge_background(tariff_code)
            elif state != "unchanged":
                self._usage_insights_input_signature = None
                self._usage_dashboard_insight = None
                self._usage_daily_costs = []
                if state == "key-required":
                    self._set_usage_empty_state("Usage history needs an API key",
                        "Add your Octopus API key and account number in Preferences to show usage history and spend. "
                        "Manual tariff setup still works for prices.")
                elif state == "account-required":
                    self._set_usage_empty_state("Usage history needs your account number",
                        "Add your Octopus account number in Preferences to show usage history and spend.")
                elif state == "keyring-error":
                    self._set_usage_empty_state("Unable to access your saved API key",
                        "Unlock your keyring or check that the password service is available, then refresh usage history again.")
                elif state == "empty" and (self.usage_refresh_in_progress or not self.usage_refresh_attempted):
                    self._set_usage_loading_state()
                else:
                    self._set_usage_empty_state("Usage history could not load",
                        "Check your API key and account number in Preferences, then refresh usage history again.")
                self._set_usage_metric_placeholders()
        if self._usage_analysis_queued:
            self._usage_analysis_queued = False
            self._update_usage_insights()
        return False

    def _finish_usage_dashboard_analysis(
        self,
        generation,
        input_signature,
        insight,
        daily_costs,
        synced_at,
    ):
        if (
            generation != self._usage_analysis_generation
            or input_signature != self._usage_insights_input_signature
        ):
            return False

        self._usage_dashboard_insight = insight
        self._usage_daily_costs = daily_costs
        self.usage_insights_row.set_subtitle(insight["summary"])
        self._set_usage_cost_graph_controls_enabled(insight["has_complete_costs"])
        self._update_spend_accuracy_ui(daily_costs, synced_at, insight["complete_cost_count"])
        self.usage_avg_label.set_text(insight["avg_text"])
        self.usage_trend_label.set_text(insight["trend_text"])
        self.usage_month_label.set_text(insight["monthly_text"])
        self.baseline_load_label.set_text(insight["baseline_text"])
        self.baseline_load_row.set_subtitle(insight["baseline_detail"])
        self.peak_usage_label.set_text(insight["peak_text"])
        self.peak_usage_row.set_subtitle(insight["peak_detail"])
        self.cheap_rate_label.set_text(insight["cheap_rate_text"])
        self.cheap_rate_row.set_subtitle(insight["cheap_rate_detail"])
        self.paid_rate_chart.set_history(insight.get("paid_rate_history", []), insight.get("paid_rate_presentation"))
        self._update_spend_labels(insight)
        self._update_usage_overview(insight)
        self._update_usage_chart_series(insight, daily_costs)
        return False

    def _update_spend_labels(self, insight):
        self.cost_daily_label.set_text(insight["daily_cost_text"])
        self.cost_total_daily_label.set_text(insight["daily_total_cost_text"])
        self.cost_trend_label.set_text(insight["cost_trend_text"])
        self.cost_month_label.set_text(insight["monthly_cost_text"])

    def _update_usage_overview(self, insight):
        if self.usage_period_mode != "recent":
            seasonal = insight.get("seasonal", {})
            self.usage_overview_title.set_text("Seasonal context")
            self.usage_overview_description.set_text(
                "Date-aligned comparisons describe household demand without attributing it to weather."
            )
            values = (
                ("average", "Last 28 days", seasonal.get("recent_average_text", "—"), "Complete days only"),
                ("change", "Year on year", seasonal.get("year_comparison_text", "—"), seasonal.get("summary", "")),
                ("monthly", "12-month average", seasonal.get("annual_average_text", "—"), "Average per complete day"),
                (
                    "rate",
                    "History",
                    f"{len(seasonal.get('chart_months', []))} months",
                    seasonal.get("coverage_text", ""),
                ),
            )
        else:
            self.usage_overview_title.set_text("Up to 30 complete days")
            self.usage_overview_description.set_text(
                "A recent baseline that does not count today until it is complete."
            )
            values = (
                ("average", "Daily average", insight.get("avg_text", "—"), "Up to 30 complete days"),
                ("change", "Seven-day change", insight.get("trend_text", "—"), "Compared with the previous seven complete days"),
                ("monthly", "Monthly guide", insight.get("monthly_text", "—"), "Thirty times the daily average"),
                ("rate", "Cheap-rate use", insight.get("cheap_rate_text", "—"), insight.get("cheap_rate_detail", "")),
            )

        for key, title, value, detail in values:
            title_label, value_label, detail_label = self.usage_metric_widgets[key]
            title_label.set_text(title)
            value_label.set_text(value)
            detail_label.set_text(detail)

    def _update_usage_chart_series(self, insight, daily_costs):
        selected_date = None
        if 0 <= self.usage_chart_selected_index < len(self.usage_chart_dates):
            selected_date = self.usage_chart_dates[self.usage_chart_selected_index]

        chart_points, chart_dates, chart_unit, chart_daily_data, rolling_average = self._get_usage_chart_series(
            insight,
            daily_costs,
        )
        self.usage_chart_points = chart_points
        self.usage_chart_dates = chart_dates
        self.usage_chart_daily_data = chart_daily_data
        self.usage_chart_rolling_average = rolling_average
        self.usage_chart_unit = chart_unit
        self.usage_chart_reference_value = (
            insight.get("seasonal", {}).get("annual_average")
            if self.usage_period_mode != "recent"
            else None
        )
        if self.usage_chart_dates:
            if selected_date in self.usage_chart_dates:
                self.usage_chart_selected_index = self.usage_chart_dates.index(selected_date)
            elif self.usage_period_mode != "recent":
                self.usage_chart_selected_index = len(self.usage_chart_dates) - 1
            else:
                self.usage_chart_selected_index = next(
                    (
                        index
                        for index in range(len(self.usage_chart_daily_data) - 1, -1, -1)
                        if not self._usage_day_has_lower_confidence(
                            self.usage_chart_daily_data[index]
                        )
                    ),
                    len(self.usage_chart_dates) - 1,
                )
        else:
            self.usage_chart_selected_index = -1
        self.usage_chart_hovered_index = -1
        seasonal = self.usage_period_mode != "recent"
        self.usage_chart_legend_bar_label.set_text(
            "Monthly daily average" if seasonal else "Daily usage"
        )
        self.usage_chart_legend_line_label.set_text(
            "3-month average" if seasonal else "7-day average"
        )
        self.usage_chart_legend_confidence_label.set_text(
            "Partial month" if seasonal else "Incomplete"
        )
        self._update_usage_selected_day_detail()
        self._set_usage_chart_layout(self._current_usage_chart_width())
        self._queue_usage_chart_static_draw()
        chart_signature = (
            self.usage_period_mode,
            self.usage_graph_mode,
            tuple(chart_dates),
            tuple(chart_points),
            tuple(rolling_average),
        )
        if chart_signature != self._usage_chart_signature:
            self._fade_widget_in(self.usage_chart_scroller)
            self._usage_chart_signature = chart_signature

    def _get_price_data_signature(self, prices):
        return tuple(
            (price.get("valid_from"), price.get("price_gbp"))
            for price in prices
        )

    def _set_usage_empty_state(self, title, description):
        self._cancel_usage_loading_delay()
        self.usage_loading_spinner.stop()
        self.usage_empty_title.set_text(title)
        self.usage_empty_description.set_text(description)
        self.usage_state_stack.set_visible_child_name("empty")

    def _set_price_empty_state(
        self,
        title,
        description,
        button_label="Try Again",
        action_name="app.refresh",
    ):
        self.price_loading_spinner.stop()
        self.price_empty_page.set_title(title)
        self.price_empty_page.set_description(description)
        self.price_empty_button.set_label(button_label)
        self.price_empty_button.set_action_name(action_name)
        self.price_state_stack.set_visible_child_name("empty")

    def _set_price_content_state(self):
        self.price_loading_spinner.stop()
        self.price_state_stack.set_visible_child_name("content")

    def _set_price_loading_state(self):
        self.price_loading_spinner.start()
        self.price_state_stack.set_visible_child_name("loading")

    def _set_usage_content_state(self):
        self._cancel_usage_loading_delay()
        self.usage_loading_spinner.stop()
        self.usage_state_stack.set_visible_child_name("content")

    def _set_usage_loading_state(self):
        if self._usage_loading_delay_id:
            return
        self.usage_loading_spinner.start()
        self.usage_state_stack.set_visible_child_name("loading")

    def _cancel_usage_loading_delay(self):
        if self._usage_loading_delay_id:
            GLib.source_remove(self._usage_loading_delay_id)
            self._usage_loading_delay_id = None

    def _show_delayed_usage_loading(self):
        self._usage_loading_delay_id = None
        if not self._closed and self.usage_state_stack.get_visible_child_name() == "pending":
            self._set_usage_loading_state()
        return False

    def _set_usage_updated_label(self, synced_at):
        self._usage_synced_at = synced_at
        self._set_last_updated_label(self.usage_updated_label, synced_at)

    def _set_usage_refreshing_label(self):
        self.usage_updated_label.set_markup("<span size='small'>Refreshing usage history...</span>")

    def _set_last_updated_label(self, label_widget, updated_at):
        label = self._format_last_updated(updated_at)
        label_widget.set_markup(markup(t"<span size='small'>Last updated: {label}</span>"))

    def _format_last_updated(self, updated_at):
        if not updated_at:
            return "Never"

        try:
            if isinstance(updated_at, str):
                updated_at = datetime.fromisoformat(updated_at)
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=UTC)
            local_dt = updated_at.astimezone(UK_TIMEZONE)
            return local_dt.strftime("%d %b %Y, %H:%M")
        except (TypeError, ValueError):
            return "Unknown"

    def _recheck_older_usage(self, dialog, account):
        self._applying_settings = True
        try:
            self.settings.set_string("octopus-account-number", account)
        finally:
            self._applying_settings = False
        self._apply_account_changes(dialog._credential_revision != dialog._usage_revision, start=False)
        dialog._usage_revision = dialog._credential_revision
        self._usage_dialog = dialog
        self.refresh_usage_history_background(force=True, older=True)

    def _apply_account_changes(self, key_changed, *, start=True):
        account = self.settings.get_string("octopus-account-number").strip()
        old = self._usage_account
        if account == old and not key_changed:
            return
        self._usage_account = account
        self._usage_epoch += 1
        self._usage_memory = None
        self._validated_history = None
        self._pending_usage = None
        if self._usage_dialog:
            self._usage_dialog._set_refresh_usage_button_state(True)
            self._usage_dialog._set_usage_status("")
            self._usage_dialog = None
        self.usage_refresh_attempted = False
        self._usage_refresh_retry_after = 0
        self._set_usage_metric_placeholders()
        self._set_usage_loading_state()
        if old and old != account:
            threading.Thread(target=self._retire_usage, args=(old,)).start()
        if self.main_view_stack.get_visible_child_name() == "usage":
            self._update_usage_insights()
        if start and account:
            self.refresh_usage_history_background(force=True)

    def _retire_usage(self, account):
        for cache in (self.usage_cache_manager, self.cache_manager):
            try:
                cache.discard(f"octopus_usage_{account}", current=lambda: self._usage_account != account)
            except OSError:
                GLib.idle_add(self._report_cache_error)

    def _report_cache_error(self):
        if not self._closed:
            self.toast_overlay.add_toast(Adw.Toast.new("Could not remove previous usage history from disk."))
        return False

    def refresh_usage_history_background(self, force=False, older=False):
        if self._closed:
            return False
        if self.usage_refresh_in_progress:
            if force:
                self._pending_usage = older or bool(self._pending_usage)
            return False
        if not force and time.monotonic() < self._usage_refresh_retry_after:
            return False
        account_number = self.settings.get_string("octopus-account-number").strip()
        if not account_number:
            return False
        self.usage_refresh_in_progress = True
        self.usage_refresh_attempted = True
        self._usage_refresh_retry_after = time.monotonic() + USAGE_RETRY_INTERVAL_SECONDS
        if self.usage_state_stack.get_visible_child_name() == "empty":
            self._set_usage_loading_state()
        self._set_usage_refreshing_label()
        thread = threading.Thread(
            target=self._refresh_usage_history_background,
            args=(account_number, force, self._usage_epoch, older), daemon=True,
        )
        thread.start()
        return True

    def _usage_cache_is_fresh(self, account_number):
        cache_key = f"octopus_usage_{account_number}"
        cached_data, cache_mtime = self._get_usage_cache(cache_key)
        if (
            not cached_data
            or "samples" not in cached_data
            or "daily_costs" not in cached_data
            or cached_data.get("cache_version") != USAGE_CACHE_VERSION
            or not isinstance(cached_data.get("daily_usage_archive"), list)
            or not (cached_data.get("cost_archive_backfilled") or cached_data.get("archive_retry_at"))
            or cached_data.get("price_band_version") != PRICE_BAND_VERSION
            or not cache_mtime
        ):
            return False

        return (time.time() - cache_mtime) < USAGE_BACKGROUND_REFRESH_INTERVAL_SECONDS

    def _get_usage_cache(self, cache_key):
        memory = self._usage_memory
        if memory and memory[0] == cache_key:
            return memory[1:]
        for cache in (self.usage_cache_manager, self.cache_manager):
            data, stamp = cache.get(cache_key)
            if data is not None and (data is self._validated_history or validated_usage_cache(data)):
                if cache_key == f"octopus_usage_{self._usage_account}":
                    self._validated_history = data
                if data.get("sync_from_mtime") and stamp:
                    data = {**data, "synced_at": datetime.fromtimestamp(stamp, UTC).isoformat()}
                return data, stamp
        return None, None

    def _refresh_usage_history_background(self, account_number, force, epoch, older):
        def current():
            return not self._closed and epoch == self._usage_epoch

        key = f"octopus_usage_{account_number}"
        published = False

        def publish(data, *, progress=True):
            nonlocal published
            if not current():
                raise OctopusApiError("Account changed.")
            # Keep the check time out of the payload so identical histories
            # can advance freshness by touching the file without rewriting it.
            stored = {**data, "sync_from_mtime": True}
            stored.pop("synced_at")
            saved = self.usage_cache_manager.set(key, stored, current=current)
            if current():
                self._usage_memory = None if saved else (key, data, time.time())
                if progress and not published:
                    GLib.idle_add(self._usage_progress, epoch)
                    published = True
            return saved

        updated = failed = False
        message = ""
        try:
            if not force and self._usage_cache_is_fresh(account_number):
                return
            api_key = get_api_key()
            if not api_key:
                raise OctopusApiError("No saved key.")
            cached, _ = self._get_usage_cache(key)
            with account_refresh(api_key, current):
                account_data = get_account_data(account_number)
                data, partial = refresh_history(
                    account_data, cached, datetime.now(UTC), force=force, older=older, publish=publish, current=current,
                )
                if not publish(data, progress=False):
                    message = "Usage refreshed in memory. Could not save it to disk."
                elif partial:
                    message = "Usage refreshed. Some historical readings or prices could not be checked."
                updated = True
        except Exception as exc:  # noqa: BLE001 - Worker boundary must release the coordinator.
            logger.debug("Usage refresh failed: %s", type(exc).__name__)
            failed = True
        finally:
            GLib.idle_add(self._finish_usage_history_background_refresh, updated, failed, epoch, older, message)

    def _usage_progress(self, epoch):
        if epoch == self._usage_epoch and not self._closed and self.main_view_stack.get_visible_child_name() == "usage":
            self._update_usage_insights()
        return False

    def _finish_usage_history_background_refresh(self, updated, failed=False, epoch=None, older=False, message=""):
        self.usage_refresh_in_progress = False
        if self._closed:
            return False
        pending = self._pending_usage
        self._pending_usage = None
        if (pending is not None and (not older or epoch != self._usage_epoch)
                and self.refresh_usage_history_background(force=True, older=pending)):
            return False
        if self._refresh_button_waiting_for_usage:
            self._refresh_button_waiting_for_usage = False
            self.header_refresh_button.set_sensitive(True)
        if epoch is not None and epoch != self._usage_epoch:
            return False
        self._set_usage_updated_label(self._usage_synced_at)
        if failed:
            message = ("Usage could not refresh. Your last saved history is still available."
                       if self._usage_dashboard_insight is not None
                       else "Usage could not refresh. Check your connection and account access, then try again.")
        if older and self._usage_dialog:
            dialog = self._usage_dialog
            self._usage_dialog = None
            if not dialog._closed:
                dialog._set_refresh_usage_button_state(True)
                dialog._set_usage_status(message or "Usage history refreshed.")
        elif message and (not failed or self.main_view_stack.get_visible_child_name() == "usage"):
            self.toast_overlay.add_toast(Adw.Toast.new(message))
        if self.main_view_stack.get_visible_child_name() == "usage":
            self._update_usage_insights()
        return False

    def _set_usage_metric_placeholders(self):
        self.usage_avg_label.set_text("—")
        self.usage_trend_label.set_text("—")
        self.usage_month_label.set_text("—")
        self.baseline_load_label.set_text("—")
        self.baseline_load_row.set_subtitle("Waiting for complete usage days.")
        self.peak_usage_label.set_text("—")
        self.peak_usage_row.set_subtitle("Waiting for usage samples.")
        self.cheap_rate_label.set_text("—")
        self.cheap_rate_row.set_subtitle("Waiting for matched historical rates.")
        self.paid_rate_chart.set_history([])
        self.cost_daily_label.set_text("—")
        self.cost_total_daily_label.set_text("—")
        self.cost_trend_label.set_text("—")
        self.cost_month_label.set_text("—")
        self.spending_group.set_description("Waiting for historical usage and rate data.")
        self.spending_group.set_title("Estimated Spend")
        self.usage_chart_selected_index = -1
        self.usage_chart_hovered_index = -1
        self.usage_chart_points = []
        self.usage_chart_dates = []
        self.usage_chart_daily_data = []
        self.usage_chart_rolling_average = []
        self.usage_chart_reference_value = None
        self.usage_chart_unit = "kWh"
        self._usage_chart_signature = None
        self._usage_insights_input_signature = None
        self._usage_analysis_generation += 1
        self._usage_dashboard_insight = None
        self._usage_daily_costs = []
        for _title_label, value_label, detail_label in self.usage_metric_widgets.values():
            value_label.set_text("—")
            detail_label.set_text("Waiting for complete usage history")
        self._update_usage_selected_day_detail()
        self._set_usage_updated_label(None)
        self._set_usage_cost_graph_controls_enabled(False)
        self._set_usage_chart_layout(self._current_usage_chart_width())
        self._queue_usage_chart_static_draw()

    def _set_usage_cost_graph_controls_enabled(self, enabled):
        enabled = enabled and self.usage_period_mode == "recent"
        self.usage_energy_cost_button.set_sensitive(enabled)
        self.usage_total_cost_button.set_sensitive(enabled)
        if not enabled and self.usage_graph_mode != "kwh":
            self.usage_graph_mode = "kwh"
            self.usage_kwh_button.set_active(True)

    def _update_spend_accuracy_ui(self, daily_costs, synced_at, complete_count=None):
        if complete_count is None:
            complete_count = len(self._get_complete_daily_costs(daily_costs, synced_at))
        total_days = len(daily_costs)
        incomplete_days = max(0, total_days - complete_count)

        if complete_count:
            self.spending_group.set_title("Historical Spend")
            totals = sum(day.get("total_cost_gbp") is not None for day in get_complete_daily_costs(daily_costs, synced_at))
            self.spending_group.set_description(
                f"{complete_count} days with matched energy rates · {totals} with standing charges · {incomplete_days} incomplete."
            )
            self.cost_trend_row.set_subtitle(
                "Compares the latest seven complete matched days with the previous seven."
            )
            return

        self.spending_group.set_title("Estimated Spend")
        self.spending_group.set_description(
            "Based on average forecast prices. Totals require a current standing charge."
        )
        self.cost_trend_row.set_subtitle(
            "Unavailable until historical rates cover 14 complete days."
        )

    def _set_usage_chart_layout(self, width):
        compact = is_compact_width(width)
        slot_count = len(self.usage_chart_points) if self.usage_chart_points else DEFAULT_CHART_SLOTS
        content_width = get_usage_chart_content_width(width, slot_count)
        content_height = get_chart_height(width)
        layout_signature = (compact, slot_count, content_width, content_height)
        if layout_signature == self._usage_chart_layout_signature:
            return

        self._usage_chart_layout_signature = layout_signature
        self.usage_chart_area.set_size_request(content_width, content_height)
        for area in (self.usage_chart_base_area, self.usage_chart_interaction_area):
            area.set_content_width(content_width)
            area.set_content_height(content_height)
        self.usage_chart_margin_left = 38 if compact else 45
        self.usage_chart_margin_right = 10 if compact else 15
        self.usage_chart_margin_top = 16 if compact else 20
        self.usage_chart_margin_bottom = 26 if compact else 30

    def _current_usage_chart_width(self):
        window_width = self.get_width() or self.settings.get_int("window-width")
        return get_usage_chart_width(window_width, get_content_margin(window_width))

    def _create_usage_legend_item(self, text, swatch_style):
        item = Gtk.Box.new(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        item.add_css_class("usage-legend-item")
        swatch = Gtk.DrawingArea.new()
        swatch.set_content_width(20)
        swatch.set_content_height(12)
        self._set_draw_func(swatch, self._draw_usage_legend_swatch, swatch_style)
        item.append(swatch)

        label = Gtk.Label.new(text)
        label.add_css_class("caption")
        label.add_css_class("dim-label")
        item.append(label)
        return item, label

    def _draw_usage_legend_swatch(self, area, cr, width, height, swatch_style):
        style_context = area.get_style_context()
        fg_color = style_context.get_color()
        accent_color = self._lookup_style_color(
            style_context,
            ("accent_color", "accent_bg_color", "blue_4"),
            (0.2, 0.4, 0.8),
        )
        bar_color = self._mix_colors(
            accent_color,
            (fg_color.red, fg_color.green, fg_color.blue),
            0.12,
        )

        if swatch_style == "line":
            cr.set_source_rgba(*accent_color, 0.9)
            cr.set_line_width(2)
            cr.move_to(1, height / 2)
            cr.line_to(width - 1, height / 2)
            cr.stroke()
            return

        cr.set_source_rgba(*bar_color, 0.76 if swatch_style == "bar" else 0.34)
        self._rounded_rectangle(cr, 3, 1, width - 6, height - 2, 2)
        cr.fill_preserve()
        if swatch_style == "incomplete":
            cr.set_source_rgba(*bar_color, 0.72)
            cr.set_line_width(1)
            cr.set_dash([2, 2], 0)
            cr.stroke()
            cr.set_dash([], 0)
        else:
            cr.new_path()

    def _connect_usage_chart_style_updates(self):
        style_manager = Adw.StyleManager.get_default()
        for property_name in ("accent-color-rgba", "accent-color", "color-scheme"):
            if style_manager.find_property(property_name):
                handler = style_manager.connect(f"notify::{property_name}", self._on_usage_chart_style_changed)
                self._style_handlers.append((style_manager, handler))

    def _on_usage_chart_style_changed(self, *_args):
        self.usage_chart_legend.queue_draw()
        self._queue_usage_chart_static_draw()

    def _queue_usage_chart_static_draw(self):
        self._usage_chart_surface = None
        self.usage_chart_base_area.queue_draw()
        self.usage_chart_interaction_area.queue_draw()

    def _queue_usage_chart_interaction_draw(self):
        self.usage_chart_interaction_area.queue_draw()

    def _get_usage_chart_series(self, insight, daily_costs):
        prepared = insight.get("chart_series", {}).get((self.usage_period_mode, self.usage_graph_mode))
        if prepared is not None:
            return prepared
        return get_usage_chart_series(insight, daily_costs, self.usage_period_mode, self.usage_graph_mode)

    def _set_usage_chart_selected_index(self, index):
        if not self.usage_chart_points:
            self.usage_chart_selected_index = -1
            self._update_usage_selected_day_detail()
            self._queue_usage_chart_interaction_draw()
            return

        self.usage_chart_selected_index = max(0, min(index, len(self.usage_chart_points) - 1))
        self._update_usage_selected_day_detail()
        self._queue_usage_chart_interaction_draw()

    def _update_usage_selected_day_detail(self):
        if (
            not self.usage_chart_daily_data
            or not (0 <= self.usage_chart_selected_index < len(self.usage_chart_daily_data))
        ):
            self.usage_selected_day_box.set_visible(False)
            self._update_usage_chart_accessible_summary()
            return

        day = self.usage_chart_daily_data[self.usage_chart_selected_index]
        date = day.get("date") or self.usage_chart_dates[self.usage_chart_selected_index]
        self.usage_selected_day_title.set_text(self._format_usage_period_label(date))

        detail_parts = []
        kwh = day.get("kwh")
        if kwh is not None:
            suffix = "/day" if day.get("is_month") else ""
            detail_parts.append(f"{float(kwh):.2f} kWh{suffix}")

        if day.get("is_month"):
            detail_parts.append(f"{day.get('day_count', 0)} complete days")

        energy_cost = day.get("energy_cost_gbp")
        standing_charge = day.get("standing_charge_gbp")
        total_cost = day.get("total_cost_gbp")
        if energy_cost is not None:
            detail_parts.append(f"Energy {format_gbp(energy_cost)}")
        if standing_charge is not None:
            detail_parts.append(f"Standing charge {format_gbp(standing_charge)}")
        if total_cost is not None:
            detail_parts.append(f"Total {format_gbp(total_cost)}")

        quality_note = self._describe_usage_day_quality(day)
        if quality_note:
            detail_parts.append(quality_note)

        self.usage_selected_day_detail.set_text(" · ".join(detail_parts))
        self.usage_selected_day_box.set_visible(True)
        self._update_usage_chart_accessible_summary()

    def _describe_usage_day_quality(self, day):
        if day.get("kwh") is None and day.get("energy_cost_gbp") is None:
            return "No complete data available"
        if day.get("is_month"):
            if day.get("day_count", 0) < day.get("expected_days", 0):
                return "Partial month"
            return "Complete month"
        notes = []
        if day.get("missing_rate_count", 0):
            notes.append(f"Prices missing for {day['missing_rate_count']} readings")
        if day.get("sample_count") is not None and not is_complete_usage_day(
            day.get("date"), day.get("sample_count", 0),
        ):
            expected = expected_half_hours_for_local_day(datetime.fromisoformat(day["date"]).date())
            notes.append(f"{day['sample_count']} of {expected} readings available")
        if notes:
            if day.get("last_checked"):
                notes.append(f"Last rechecked {day['last_checked'][:10]}")
            return " · ".join(notes)
        if day.get("total_cost_gbp") is not None:
            return "Matched historical rates"
        return ""

    def _update_usage_chart_accessible_summary(self):
        properties = [
            Gtk.AccessibleProperty.LABEL,
            Gtk.AccessibleProperty.DESCRIPTION,
            Gtk.AccessibleProperty.ORIENTATION,
        ]
        values = [
            "Usage history chart",
            "No usage history is loaded.",
            int(Gtk.Orientation.HORIZONTAL),
        ]

        if self.usage_chart_points:
            index = self._usage_chart_selection_base_index()
            properties.extend([
                Gtk.AccessibleProperty.VALUE_MIN,
                Gtk.AccessibleProperty.VALUE_MAX,
                Gtk.AccessibleProperty.VALUE_NOW,
                Gtk.AccessibleProperty.VALUE_TEXT,
            ])
            values.extend([
                1.0,
                float(len(self.usage_chart_points)),
                float(index + 1),
                self._build_accessible_usage_day_summary(index),
            ])
            period_name = "months" if self.usage_period_mode != "recent" else "days"
            values[1] = (
                "Usage history. Use the left and right arrow keys "
                f"to review individual {period_name}."
            )
            if 0 <= self.usage_chart_selected_index < len(self.usage_chart_points):
                values[1] = self._build_accessible_usage_day_summary(self.usage_chart_selected_index)

        self.usage_chart_area.update_property(properties, values)

    def _usage_chart_selection_base_index(self):
        if 0 <= self.usage_chart_selected_index < len(self.usage_chart_points):
            return self.usage_chart_selected_index
        if 0 <= self.usage_chart_hovered_index < len(self.usage_chart_points):
            return self.usage_chart_hovered_index
        return max(0, len(self.usage_chart_points) - 1)

    def _build_accessible_usage_day_summary(self, index):
        if not self.usage_chart_daily_data or not (0 <= index < len(self.usage_chart_daily_data)):
            return "No usage data for this day."

        day = self.usage_chart_daily_data[index]
        date = day.get("date") or self.usage_chart_dates[index]
        parts = [f"{self._format_usage_period_label(date)}."]
        kwh = day.get("kwh")
        if kwh is not None:
            unit = "kilowatt hours per day" if day.get("is_month") else "kilowatt hours"
            parts.append(f"{float(kwh):.2f} {unit}.")

        energy_cost = day.get("energy_cost_gbp")
        standing_charge = day.get("standing_charge_gbp")
        total_cost = day.get("total_cost_gbp")
        if energy_cost is not None:
            parts.append(f"Energy {format_gbp(energy_cost)}.")
        if standing_charge is not None:
            parts.append(f"Standing charge {format_gbp(standing_charge)}.")
        if total_cost is not None:
            parts.append(f"Total {format_gbp(total_cost)}.")

        quality_note = self._describe_usage_day_quality(day)
        if quality_note:
            parts.append(f"{quality_note}.")
        period_name = "Month" if self.usage_period_mode != "recent" else "Day"
        parts.append(f"{period_name} {index + 1} of {len(self.usage_chart_points)}.")
        return " ".join(parts)

    def on_usage_chart_motion(self, _controller, x, _y):
        index = self._get_usage_chart_index_at_x(x)
        if index is None:
            if self.usage_chart_hovered_index != -1:
                self.on_usage_chart_leave(_controller)
            return

        if index != self.usage_chart_hovered_index:
            self.usage_chart_hovered_index = index
            self._queue_usage_chart_interaction_draw()

    def on_usage_chart_leave(self, _controller):
        if self.usage_chart_hovered_index != -1:
            self.usage_chart_hovered_index = -1
            self._queue_usage_chart_interaction_draw()

    def on_usage_chart_click(self, _gesture, _n_press, x, _y):
        index = self._get_usage_chart_index_at_x(x)
        if index is not None:
            self.usage_chart_area.grab_focus()
            self._set_usage_chart_selected_index(index)

    def on_usage_chart_key_pressed(self, _controller, keyval, _keycode, _state):
        if not self.usage_chart_points:
            return False

        base_index = self._usage_chart_selection_base_index()
        if keyval in (Gdk.KEY_Left, Gdk.KEY_KP_Left, Gdk.KEY_h):
            self._set_usage_chart_selected_index(base_index - 1)
        elif keyval in (Gdk.KEY_Right, Gdk.KEY_KP_Right, Gdk.KEY_l):
            self._set_usage_chart_selected_index(base_index + 1)
        elif keyval in (Gdk.KEY_Home, Gdk.KEY_KP_Home):
            self._set_usage_chart_selected_index(0)
        elif keyval in (Gdk.KEY_End, Gdk.KEY_KP_End):
            self._set_usage_chart_selected_index(len(self.usage_chart_points) - 1)
        elif keyval in (Gdk.KEY_Page_Up, Gdk.KEY_KP_Page_Up):
            self._set_usage_chart_selected_index(base_index - 7)
        elif keyval in (Gdk.KEY_Page_Down, Gdk.KEY_KP_Page_Down):
            self._set_usage_chart_selected_index(base_index + 7)
        else:
            return False

        width = self.usage_chart_area.get_width() - self.usage_chart_margin_left - self.usage_chart_margin_right
        bar_width = width / len(self.usage_chart_points)
        left = self.usage_chart_margin_left + self.usage_chart_selected_index * bar_width
        self.usage_chart_scroller.get_hadjustment().clamp_page(left - 4, left + bar_width + 4)
        return True

    def _get_complete_daily_costs(self, daily_costs, synced_at):
        return get_complete_daily_costs(daily_costs, synced_at)

    def _refresh_standing_charge_background(self, selected_tariff_code):
        if selected_tariff_code in self._standing_charge_fetches:
            return

        self._standing_charge_fetches.add(selected_tariff_code)
        thread = threading.Thread(
            target=self._fetch_standing_charge_background,
            args=(selected_tariff_code,),
        )
        thread.daemon = True
        thread.start()

    def _fetch_standing_charge_background(self, selected_tariff_code):
        try:
            product_code = extract_product_code(selected_tariff_code)
            url = f"https://api.octopus.energy/v1/products/{product_code}/electricity-tariffs/{selected_tariff_code}/standing-charges/"
            start, end = get_price_request_period(datetime.now(UTC))
            url += f"?period_from={self._format_octopus_datetime(start)}&period_to={self._format_octopus_datetime(end)}"
            standing = current_rate_record(fetch_pages(url), datetime.now(UTC))
            if standing and self.cache_manager.set(f"octopus_standing_charge_{selected_tariff_code}", standing):
                GLib.idle_add(self._finish_standing_charge_refresh, selected_tariff_code, True)
                return
        except (requests.RequestException, OctopusApiError):
            pass
        GLib.idle_add(self._finish_standing_charge_refresh, selected_tariff_code, False)

    def _finish_standing_charge_refresh(self, selected_tariff_code, saved):
        self._standing_charge_fetches.discard(selected_tariff_code)
        if saved and selected_tariff_code == self._price_identity[0]:
            self._refresh_usage_estimate()
        return False

    def on_usage_chart_query_tooltip(self, _widget, x, _y, _keyboard_mode, tooltip):
        index = self._get_usage_chart_index_at_x(x)
        if index is None or index >= len(self.usage_chart_daily_data):
            return False

        day = self.usage_chart_daily_data[index]
        date = day.get("date") or self.usage_chart_dates[index]
        lines = [markup(t"<b>{self._format_usage_period_label(date)}</b>")]

        kwh = day.get("kwh")
        if kwh is not None:
            suffix = "/day" if day.get("is_month") else ""
            lines.append(f"{float(kwh):.2f} kWh{suffix}")
        if day.get("is_month"):
            lines.append(f"{day.get('day_count', 0)} complete days")

        energy_cost = day.get("energy_cost_gbp")
        total_cost = day.get("total_cost_gbp")
        standing_charge = day.get("standing_charge_gbp")
        if energy_cost is not None:
            lines.append(f"Energy: {format_gbp(energy_cost)}")
        if standing_charge is not None:
            lines.append(f"Standing charge: {format_gbp(standing_charge)}")
        if total_cost is not None:
            lines.append(f"Total: {format_gbp(total_cost)}")

        quality_note = self._describe_usage_day_quality(day)
        if quality_note:
            lines.append(quality_note)

        tooltip.set_markup("\n".join(lines))
        return True

    def _get_usage_chart_index_at_x(self, x):
        if not self.usage_chart_points:
            return None

        width = self.usage_chart_area.get_width()
        margin_left = getattr(self, "usage_chart_margin_left", 45)
        margin_right = getattr(self, "usage_chart_margin_right", 15)
        chart_width = width - margin_left - margin_right
        if chart_width <= 0 or not (margin_left <= x <= width - margin_right):
            return None

        chart_x = x - margin_left
        bar_width = chart_width / len(self.usage_chart_points)
        index = int(chart_x / bar_width)
        if 0 <= index < len(self.usage_chart_points):
            return index

        return None

    def _lookup_style_color(self, style_context, color_names, fallback):
        for color_name in color_names:
            success, color = style_context.lookup_color(color_name)
            if success:
                return (color.red, color.green, color.blue)

        return fallback

    def _mix_colors(self, base_color, tint_color, tint_amount):
        return tuple(
            base_component * (1 - tint_amount) + tint_component * tint_amount
            for base_component, tint_component in zip(base_color, tint_color, strict=True)
        )

    def _draw_usage_chart_interaction(self, area, cr, width, height):
        if not self.usage_chart_points:
            return

        margin_left = getattr(self, "usage_chart_margin_left", 45)
        margin_right = getattr(self, "usage_chart_margin_right", 15)
        margin_top = getattr(self, "usage_chart_margin_top", 20)
        margin_bottom = getattr(self, "usage_chart_margin_bottom", 30)
        chart_width = width - margin_left - margin_right
        chart_height = height - margin_top - margin_bottom
        if chart_width <= 0 or chart_height <= 0:
            return

        style_context = area.get_style_context()
        fg_color = style_context.get_color()
        accent_color = self._lookup_style_color(
            style_context,
            ("accent_color", "accent_bg_color", "blue_4"),
            (0.2, 0.4, 0.8),
        )
        hover_color = self._mix_colors(
            accent_color,
            (fg_color.red, fg_color.green, fg_color.blue),
            0.4,
        )
        for index in {self.usage_chart_hovered_index, self.usage_chart_selected_index}:
            if not (0 <= index < len(self.usage_chart_points)):
                continue
            left_x = margin_left + (index * chart_width) / len(self.usage_chart_points)
            right_x = margin_left + ((index + 1) * chart_width) / len(self.usage_chart_points)
            self._draw_usage_day_selection(
                cr,
                hover_color,
                left_x,
                right_x,
                margin_top,
                chart_height,
                index == self.usage_chart_selected_index,
            )

    def _draw_usage_chart(self, area, cr, width, height):
        color = area.get_color()
        found, accent = area.get_style_context().lookup_color("accent_color")
        key = (width, height, area.get_scale_factor(), color.red, color.green, color.blue,
               found, accent.red, accent.green, accent.blue)
        if self._usage_chart_surface is None or self._usage_chart_surface[0] != key:
            surface = cairo.RecordingSurface(cairo.CONTENT_COLOR_ALPHA, (0, 0, width, height))
            self._draw_usage_chart_contents(area, cairo.Context(surface), width, height)
            self._usage_chart_surface = (key, surface)
        cr.set_source_surface(self._usage_chart_surface[1])
        cr.paint()

    def _draw_usage_chart_contents(self, _area, cr, width, height):
        margin_left = getattr(self, "usage_chart_margin_left", 45)
        margin_right = getattr(self, "usage_chart_margin_right", 15)
        margin_top = getattr(self, "usage_chart_margin_top", 20)
        margin_bottom = getattr(self, "usage_chart_margin_bottom", 30)

        chart_width = width - margin_left - margin_right
        chart_height = height - margin_top - margin_bottom
        if chart_width <= 0 or chart_height <= 0:
            return

        style_context = _area.get_style_context()
        fg_color = style_context.get_color()

        if not self.usage_chart_points:
            return

        points = self.usage_chart_points
        range_values = [
            value
            for value in [*points, *self.usage_chart_rolling_average]
            if value is not None
        ]
        if self.usage_chart_reference_value is not None:
            range_values.append(float(self.usage_chart_reference_value))
        if self.usage_graph_mode == "total_cost_gbp":
            for day in self.usage_chart_daily_data:
                standing_charge = day.get("standing_charge_gbp")
                energy_cost = day.get("energy_cost_gbp")
                if standing_charge is not None:
                    range_values.append(float(standing_charge))
                if energy_cost is not None and float(energy_cost) < 0:
                    range_values.append(float(energy_cost))

        min_value = min(range_values) if range_values else 0.0
        max_value = max(0, max(range_values)) if range_values else 1.0
        display_min_value = min(0, min_value)
        value_range = max_value - display_min_value
        if value_range <= 0:
            value_range = 0.01

        zero_y = (
            margin_top + chart_height * (max_value / value_range)
            if display_min_value < 0
            else margin_top + chart_height
        )

        ideal_step = value_range / 5
        if ideal_step > 0:
            magnitude = 10 ** math.floor(math.log10(ideal_step))
            normalized_step = ideal_step / magnitude
            if normalized_step < 1.6:
                step = 1 * magnitude
            elif normalized_step < 3.5:
                step = 2 * magnitude
            elif normalized_step < 7.5:
                step = 5 * magnitude
            else:
                step = 10 * magnitude
        else:
            step = 1.0

        cr.set_font_size(10)
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)

        self._draw_usage_period_context(
            cr,
            fg_color,
            width,
            margin_left,
            margin_top,
            chart_width,
            chart_height,
        )

        current_grid_value = math.ceil(display_min_value / step) * step
        while current_grid_value <= max_value + 0.0001:
            line_y = zero_y - (current_grid_value / value_range) * chart_height
            cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.1)
            cr.set_line_width(1.0)
            cr.move_to(margin_left, round(line_y) + 0.5)
            cr.line_to(margin_left + chart_width, round(line_y) + 0.5)
            cr.stroke()

            chart_unit = getattr(self, "usage_chart_unit", "kWh")
            if chart_unit == "£":
                label = (
                    format_gbp(current_grid_value)
                    if current_grid_value < 10
                    else format_gbp(current_grid_value, decimals=0)
                )
            else:
                label_value = f"{current_grid_value:.0f}" if current_grid_value >= 10 else f"{current_grid_value:.1f}"
                label = f"{label_value}kWh"
            extents = cr.text_extents(label)
            cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.5)
            label_y = line_y - (extents.height / 2 + extents.y_bearing)
            cr.move_to(margin_left - extents.width - 5, label_y)
            cr.show_text(label)

            current_grid_value += step

        accent_color = self._lookup_style_color(
            style_context,
            ("accent_color", "accent_bg_color", "blue_4"),
            (0.2, 0.4, 0.8),
        )
        fg_rgb = (fg_color.red, fg_color.green, fg_color.blue)
        base_color = self._mix_colors(accent_color, fg_rgb, 0.12)
        success, color = style_context.lookup_color("green_4")
        negative_color = (color.red, color.green, color.blue) if success else (0.2, 0.8, 0.2)
        standing_color = self._mix_colors(fg_rgb, accent_color, 0.18)

        for idx, value in enumerate(points):
            if value is None:
                continue
            bar_x_start = margin_left + (idx * chart_width) / len(points)
            bar_x_end = margin_left + ((idx + 1) * chart_width) / len(points)
            bar_x = round(bar_x_start)
            bar_width = max(1, round(bar_x_end) - bar_x)
            day = self.usage_chart_daily_data[idx] if idx < len(self.usage_chart_daily_data) else {}
            lower_confidence = self._usage_day_has_lower_confidence(day)
            if self.usage_graph_mode == "total_cost_gbp":
                self._draw_total_usage_bar(
                    cr,
                    day,
                    bar_x,
                    bar_width,
                    zero_y,
                    value_range,
                    chart_height,
                    standing_color,
                    base_color,
                    negative_color,
                    lower_confidence,
                )
            else:
                self._draw_simple_usage_bar(
                    cr,
                    value,
                    bar_x,
                    bar_width,
                    zero_y,
                    value_range,
                    chart_height,
                    negative_color if value < 0 else base_color,
                    lower_confidence,
                )

        self._draw_usage_rolling_average(
            cr,
            self.usage_chart_rolling_average,
            margin_left,
            chart_width,
            zero_y,
            value_range,
            chart_height,
            accent_color,
        )
        self._draw_usage_reference_line(
            cr,
            accent_color,
            margin_left,
            chart_width,
            zero_y,
            value_range,
            chart_height,
        )

        cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.5)
        cr.set_font_size(9 if is_compact_width(width) else 10)
        label_interval = get_time_label_interval(width, len(points))
        last_index = len(points) - 1
        for idx in range(0, len(points), label_interval):
            if not self.usage_chart_dates or idx >= len(self.usage_chart_dates) or idx == last_index:
                continue

            date_label = self._format_usage_axis_label(self.usage_chart_dates[idx])
            extents = cr.text_extents(date_label)
            bar_x_center = margin_left + ((idx + 0.5) * chart_width) / len(points)
            text_x = round(bar_x_center - extents.width / 2)
            text_y = height - 10
            cr.move_to(text_x, text_y)
            cr.show_text(date_label)

        if self.usage_chart_dates:
            last_label = self._format_usage_axis_label(self.usage_chart_dates[last_index])
            extents = cr.text_extents(last_label)
            text_x = margin_left + chart_width - extents.width
            text_y = height - 10
            cr.move_to(text_x, text_y)
            cr.show_text(last_label)

    def _draw_usage_period_context(
        self,
        cr,
        fg_color,
        width,
        margin_left,
        margin_top,
        chart_width,
        chart_height,
    ):
        if len(self.usage_chart_dates) < 2:
            return

        if self.usage_period_mode != "recent":
            self._draw_usage_seasonal_context(
                cr,
                fg_color,
                width,
                margin_left,
                margin_top,
                chart_width,
                chart_height,
            )
            return

        previous_month = None
        for index, date_label in enumerate(self.usage_chart_dates):
            try:
                day_date = datetime.fromisoformat(date_label).date()
            except ValueError:
                continue

            if previous_month is None:
                previous_month = day_date.month
                continue

            if day_date.month == previous_month:
                continue

            boundary_x = margin_left + (index * chart_width) / len(self.usage_chart_dates)
            cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.16)
            cr.set_line_width(1.0)
            cr.set_dash([3.0, 4.0], 0)
            cr.move_to(round(boundary_x) + 0.5, margin_top + 4)
            cr.line_to(round(boundary_x) + 0.5, margin_top + chart_height)
            cr.stroke()
            cr.set_dash([], 0)

            month_label = day_date.strftime("%b")
            cr.set_font_size(9 if is_compact_width(width) else 10)
            extents = cr.text_extents(month_label)
            cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.44)
            cr.move_to(boundary_x + 5, margin_top + extents.height + 2)
            cr.show_text(month_label)
            previous_month = day_date.month

    def _draw_usage_seasonal_context(
        self,
        cr,
        fg_color,
        width,
        margin_left,
        margin_top,
        chart_width,
        chart_height,
    ):
        parsed_dates = []
        for date_label in self.usage_chart_dates:
            try:
                parsed_dates.append(datetime.fromisoformat(date_label).date())
            except (TypeError, ValueError):
                parsed_dates.append(None)

        slot_count = len(parsed_dates)
        for index, month_date in enumerate(parsed_dates):
            if month_date is None:
                continue
            quarter = ((month_date.month - 1) // 3) + 1
            left_x = margin_left + (index * chart_width) / slot_count
            right_x = margin_left + ((index + 1) * chart_width) / slot_count
            if quarter % 2 == 0:
                cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.025)
                cr.rectangle(left_x, margin_top, right_x - left_x, chart_height)
                cr.fill()

            if index == 0 or month_date.month not in (1, 4, 7, 10):
                continue

            is_year_boundary = month_date.month == 1
            cr.set_source_rgba(
                fg_color.red,
                fg_color.green,
                fg_color.blue,
                0.24 if is_year_boundary else 0.11,
            )
            cr.set_line_width(1.5 if is_year_boundary else 1.0)
            cr.move_to(round(left_x) + 0.5, margin_top + 3)
            cr.line_to(round(left_x) + 0.5, margin_top + chart_height)
            cr.stroke()

            label = str(month_date.year) if is_year_boundary else f"Q{quarter}"
            cr.set_font_size(9 if is_compact_width(width) else 10)
            extents = cr.text_extents(label)
            cr.set_source_rgba(fg_color.red, fg_color.green, fg_color.blue, 0.46)
            cr.move_to(left_x + 5, margin_top + extents.height + 2)
            cr.show_text(label)

    def _draw_usage_reference_line(
        self,
        cr,
        color,
        margin_left,
        chart_width,
        zero_y,
        value_range,
        chart_height,
    ):
        if self.usage_period_mode == "recent" or self.usage_chart_reference_value is None:
            return

        reference_value = float(self.usage_chart_reference_value)
        reference_y = zero_y - (reference_value / value_range) * chart_height
        cr.save()
        cr.set_source_rgba(*color, 0.5)
        cr.set_line_width(1.2)
        cr.set_dash([5, 4], 0)
        cr.move_to(margin_left, round(reference_y) + 0.5)
        cr.line_to(margin_left + chart_width, round(reference_y) + 0.5)
        cr.stroke()
        cr.set_dash([], 0)

        label = f"Annual avg {reference_value:.1f}"
        cr.set_font_size(9)
        extents = cr.text_extents(label)
        cr.set_source_rgba(*color, 0.78)
        cr.move_to(margin_left + chart_width - extents.width - 4, reference_y - 4)
        cr.show_text(label)
        cr.restore()

    def _draw_usage_day_selection(self, cr, color, left_x, right_x, margin_top, chart_height, selected):
        width = max(1, right_x - left_x)
        alpha = 0.17 if selected else 0.055
        cr.save()
        self._rounded_rectangle(cr, left_x + 1, margin_top + 2, max(1, width - 2), chart_height - 4, 6)
        cr.set_source_rgba(color[0], color[1], color[2], alpha)
        cr.fill_preserve()
        if selected:
            cr.set_source_rgba(color[0], color[1], color[2], 0.55)
            cr.set_line_width(1.2)
            cr.stroke()
        else:
            cr.new_path()
        cr.restore()

    def _draw_simple_usage_bar(
        self,
        cr,
        value,
        bar_x,
        bar_width,
        zero_y,
        value_range,
        chart_height,
        color,
        lower_confidence,
    ):
        bar_height = abs(value / value_range) * chart_height
        bar_y = zero_y - bar_height if value >= 0 else zero_y
        fill_alpha = 0.76 if not lower_confidence else 0.34
        rect_width = max(1, bar_width - 1)

        cr.set_source_rgba(color[0] * 0.82, color[1] * 0.82, color[2] * 0.82, fill_alpha)
        self._rounded_rectangle(
            cr,
            bar_x,
            bar_y,
            rect_width,
            max(1, bar_height),
            min(2.5, rect_width / 2),
        )
        cr.fill()
        if lower_confidence:
            self._outline_uncertain_usage_bar(cr, color, bar_x, bar_y, rect_width, max(1, bar_height))

    def _draw_total_usage_bar(
        self,
        cr,
        day,
        bar_x,
        bar_width,
        zero_y,
        value_range,
        chart_height,
        standing_color,
        energy_color,
        negative_color,
        lower_confidence,
    ):
        standing_charge = float(day.get("standing_charge_gbp") or 0.0)
        energy_cost = float(day.get("energy_cost_gbp") or 0.0)
        rect_width = max(1, bar_width - 1)
        fill_alpha = 0.76 if not lower_confidence else 0.34

        standing_height = abs(standing_charge / value_range) * chart_height
        standing_y = zero_y - standing_height
        cr.set_source_rgba(standing_color[0], standing_color[1], standing_color[2], fill_alpha * 0.72)
        self._rounded_rectangle(
            cr,
            bar_x,
            standing_y,
            rect_width,
            max(1, standing_height),
            min(2.5, rect_width / 2),
        )
        cr.fill()

        energy_color = negative_color if energy_cost < 0 else energy_color
        energy_height = abs(energy_cost / value_range) * chart_height
        if energy_cost >= 0:
            energy_y = standing_y - energy_height
        else:
            energy_y = zero_y

        cr.set_source_rgba(energy_color[0] * 0.82, energy_color[1] * 0.82, energy_color[2] * 0.82, fill_alpha)
        self._rounded_rectangle(
            cr,
            bar_x,
            energy_y,
            rect_width,
            max(1, energy_height),
            min(2.5, rect_width / 2),
        )
        cr.fill()

        if lower_confidence:
            top_y = min(standing_y, energy_y)
            bottom_y = max(zero_y, energy_y + energy_height)
            self._outline_uncertain_usage_bar(cr, energy_color, bar_x, top_y, rect_width, max(1, bottom_y - top_y))

    def _outline_uncertain_usage_bar(self, cr, color, x, y, width, height):
        cr.save()
        cr.set_source_rgba(color[0], color[1], color[2], 0.68)
        cr.set_line_width(1.0)
        cr.set_dash([2.0, 2.0], 0)
        cr.rectangle(x + 0.5, y + 0.5, max(1, width - 1), max(1, height - 1))
        cr.stroke()
        cr.set_dash([], 0)
        cr.move_to(x + 1, y + height - 1)
        cr.line_to(x + width - 1, y + 1)
        cr.stroke()
        cr.restore()

    def _draw_usage_rolling_average(
        self,
        cr,
        rolling_average,
        margin_left,
        chart_width,
        zero_y,
        value_range,
        chart_height,
        accent_color,
    ):
        if len(rolling_average) < 2:
            return

        cr.save()
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_width(4.5)
        cr.set_source_rgba(accent_color[0], accent_color[1], accent_color[2], 0.16)
        self._trace_usage_line(cr, rolling_average, margin_left, chart_width, zero_y, value_range, chart_height)
        cr.stroke()
        cr.set_line_width(2.0)
        cr.set_source_rgba(accent_color[0], accent_color[1], accent_color[2], 0.78)
        self._trace_usage_line(cr, rolling_average, margin_left, chart_width, zero_y, value_range, chart_height)
        cr.stroke()
        cr.restore()

    def _trace_usage_line(self, cr, values, margin_left, chart_width, zero_y, value_range, chart_height):
        path_started = False
        for index, value in enumerate(values):
            if value is None:
                path_started = False
                continue
            point_x = margin_left + ((index + 0.5) * chart_width) / len(values)
            point_y = zero_y - (value / value_range) * chart_height
            if not path_started:
                cr.move_to(point_x, point_y)
                path_started = True
            else:
                cr.line_to(point_x, point_y)

    def _usage_day_has_lower_confidence(self, day):
        if day.get("is_month"):
            return day.get("day_count", 0) < day.get("expected_days", 0)
        return day.get("kwh") is None or bool(day.get("missing_rate_count", 0)) or bool(
            day.get("sample_count")
            and not is_complete_usage_day(day.get("date"), day.get("sample_count", 0))
        )

    def _format_usage_period_label(self, date_text):
        try:
            day = datetime.fromisoformat(date_text).date()
        except (TypeError, ValueError):
            return date_text or "Unknown period"
        if self.usage_period_mode != "recent":
            return day.strftime("%B %Y")
        return f"{day.strftime('%A')} {day.day} {day.strftime('%B %Y')}"

    def _format_usage_axis_label(self, date_text):
        try:
            day = datetime.fromisoformat(date_text).date()
        except (TypeError, ValueError):
            return date_text or ""
        if self.usage_period_mode != "recent":
            return day.strftime("%b")
        return f"{day.day} {day.strftime('%b')}"

    def _rounded_rectangle(self, cr, x, y, width, height, radius):
        radius = min(radius, width / 2, height / 2)
        cr.new_sub_path()
        cr.arc(x + width - radius, y + radius, radius, -math.pi / 2, 0)
        cr.arc(x + width - radius, y + height - radius, radius, 0, math.pi / 2)
        cr.arc(x + radius, y + height - radius, radius, math.pi / 2, math.pi)
        cr.arc(x + radius, y + radius, radius, math.pi, 3 * math.pi / 2)
        cr.close_path()

    def _apply_price_summary_classes(self):
        for widget in (self.price_card, self.compact_price_box):
            widget.remove_css_class("price-high")
            widget.remove_css_class("price-medium")
            widget.remove_css_class("price-low")
            widget.remove_css_class("price-negative")
            if self.price_summary_css_class:
                widget.add_css_class(self.price_summary_css_class)

    def _queue_price_summary_refresh(self):
        for widget in (
            self.price_card_stack,
            self.price_card,
            self.compact_price_box,
            self.compact_price_title,
            self.compact_price_description,
        ):
            widget.queue_allocate()
            widget.queue_draw()
