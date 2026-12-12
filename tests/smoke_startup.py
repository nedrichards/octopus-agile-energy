"""Construct and map real GTK workspaces on an isolated Broadway display."""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch


def smoke(resource_path):
    import cairo
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from src.ui.main_window import MainWindow
    from src.ui.preferences_window import PreferencesDialog
    from src.ui.setup_window import SetupWindow
    from src.ui.styles import get_css
    from src.usage_history import merge_usage_history

    invalid_tab = subprocess.run(
        [sys.executable, "-m", "src.main", "--tab=invalid"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=5, check=False,
    )
    assert invalid_tab.returncode == 2 and "--tab must be" in invalid_tab.stderr, invalid_tab

    Gio.Resource.load(str(resource_path))._register()
    settings = Gio.Settings.new("com.nedrichards.octopusagile")
    settings.set_boolean("setup-completed", True)
    settings.set_string("selected-tariff-code", "E-1R-AGILE-SMOKE-A")
    application = Adw.Application(application_id="com.example.AgileRatesStartupSmoke",
                                  flags=Gio.ApplicationFlags.NON_UNIQUE)
    application.register(None)
    css = Gtk.CssProvider.new()
    css.load_from_string(get_css())
    Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    # Broadway can take several frames to remap the view on a busy builder.
    layout_timeout = 15
    errors = []
    sys.excepthook = lambda *error: (errors.append(error), sys.__excepthook__(*error))

    # Exercise real widget construction and layout without any service workers.
    with patch.object(MainWindow, "refresh_price"), \
            patch.object(MainWindow, "refresh_usage_history_background"), \
            patch.object(MainWindow, "_update_usage_insights"), \
            patch("src.ui.main_window.get_api_key", return_value="synthetic"), \
            patch.object(MainWindow, "_refresh_standing_charge_background"):

        for width in (390, 1024, 1503):
            settings.set_int("window-width", width)
            window = MainWindow(application=application, initial_main_view="usage")
            try:
                start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
                step = timedelta(minutes=30)
                samples = [{"interval_start": (start - i * step).isoformat(), "consumption": 0.2}
                           for i in range(1, 48 * 31) if not 48 * 7 <= i <= 48 * 9]
                data = merge_usage_history(None, samples, [], start)
                prices = [{"valid_from": start + i * step, "valid_to": start + (i + 1) * step,
                           "price_gbp": (i % 20 - 3) / 100 + 0.0017} for i in range(150) if i != 54]
                window._apply_processed_prices(prices, window._fetch_generation, start)
                with patch.object(window, "_get_usage_cache", return_value=(data, 1)):
                    window._load_usage_dashboard_background(window._usage_analysis_generation, "synthetic", "", prices, None)
                if width > 1024:
                    # Broadway defaults to a 1024px display.
                    window.set_size_request(width, 1002)
                window.present()
                for view in ("prices", "plan", "usage"):
                    window.show_main_view(view)
                    # A mapped stack can still be waiting for its child allocation,
                    # particularly on Broadway without a connected browser.
                    plot = {"prices": window.price_chart, "plan": window.plan_price_chart,
                            "usage": window.usage_chart_area}[view]
                    end = time.monotonic() + layout_timeout
                    context = GLib.MainContext.default()
                    while time.monotonic() < end:
                        while context.pending() and time.monotonic() < end:
                            context.iteration(False)
                        if (plot.get_mapped() and plot.get_width() > 0
                                and (view != "plan" or window.best_slot_start_time)):
                            break
                        time.sleep(0.005)
                    else:
                        raise AssertionError((view, width, plot.get_mapped(), plot.get_width(), errors))
                    assert window.main_view_stack.get_visible_child_name() == view
                    assert window.main_view_stack.get_visible_child().get_mapped(), view
                    assert not errors, errors
                    assert (window.get_width() <= width if width == 390 else window.get_width() >= 1000), (view, width, window.get_width())
                    assert window.switcher_bar.get_reveal() == (width == 390)
                    if view == "prices":
                        assert window.price_card_description.get_visible()
                        rate = window.current_price_data["price_gbp"]
                        text = f"{'-' if rate < 0 else ''}£{abs(rate):.2f}/kWh"
                        assert window.price_summary_title == text
                        assert text in window.price_chart._build_accessible_slot_summary(0)
                        assert "–" in window.price_card_description.get_text()
                        chart = window.price_chart
                        chart.set_compact_mode(True, width, 60)
                        chart.set_prices(prices[:60], 0)
                        chart.set_highlight_range(start + step / 2, start + 2.5 * step)
                        end = time.monotonic() + 0.15
                        while time.monotonic() < end:
                            GLib.MainContext.default().iteration(False)
                            time.sleep(0.005)
                        geo = chart._get_chart_geometry(chart.get_width(), chart.get_height())
                        assert geo["highlight_x_start"] == geo["points"][0][0]
                        assert chart._span == 61
                        for key, index in ((Gdk.KEY_End, 59), (Gdk.KEY_Left, 58), (Gdk.KEY_Home, 0)):
                            assert chart.on_key_pressed(None, key, 0, 0)
                            adjustment = window.chart_scroller.get_hadjustment()
                            x = chart.get_bar_start_x(index)
                            left = adjustment.get_value()
                            assert left <= x < left + adjustment.get_page_size(), (left, x, adjustment.get_page_size())
                    elif view == "usage":
                        assert window.usage_state_stack.get_visible_child_name() == "content"
                        assert None in window.usage_chart_points
                        if width == 1503:
                            assert window.wide_usage_box.get_width() == 1439
                            # GTK clamps invalid natural heights before returning
                            # them. Fail on its diagnostic during measurement.
                            flags = GLib.LogLevelFlags
                            previous = GLib.log_set_always_fatal(flags.LEVEL_WARNING | flags.LEVEL_CRITICAL | flags.LEVEL_ERROR)
                            try:
                                row = window.wide_usage_box
                                row.queue_resize()
                                minimum, natural, *_ = row.measure(Gtk.Orientation.VERTICAL, 1439)
                                assert 0 < minimum <= natural
                            finally:
                                GLib.log_set_always_fatal(previous)
                        window.usage_period_box.set_selected(1)
                        window.usage_period_box.set_selected(0)
                    else:
                        assert window.best_slot_start_time
                        # A late result must remain visible when the viewport narrows.
                        chart = window.plan_price_chart
                        adjustment = window.plan_chart_scroller.get_hadjustment()
                        expected_layout = {390: "narrow", 1024: "wide", 1503: "expanded"}[width]
                        assert window.plan_layout_view.get_layout_name() == expected_layout
                        if width == 1503:
                            assert chart.get_width() == 1439 and chart.get_height() > 550
                            assert adjustment.get_upper() == adjustment.get_page_size()
                            vertical = window.plan_viewport.get_vadjustment()
                            assert vertical.get_upper() == vertical.get_page_size()
                            assert chart.deadline and window.start_within_row.get_subtitle()
                            geo = chart._get_chart_geometry(chart.get_width(), chart.get_height())
                            slots = (chart.deadline - chart.prices[0]["valid_from"]).total_seconds() / 1800
                            assert abs(geo["deadline_x"] - chart.margin_left - slots * geo["chart_width"] / chart._span) < 0.01
                            # Past the deadline the trace stays visible, without a full-height wash.
                            surface = cairo.ImageSurface(cairo.FORMAT_A8, chart.get_width(), chart.get_height())
                            chart._draw_static_chart(None, cairo.Context(surface), chart.get_width(), chart.get_height())
                            surface.flush()
                            x = int(geo["points"][-2][0])
                            assert x > geo["deadline_x"]
                            column = surface.get_data()[x::surface.get_stride()]
                            alpha = column[chart.margin_top:chart.margin_top + geo["chart_height"]]
                            assert min(alpha) == 0  # untouched chart background
                            y = int(geo["points"][-2][1])
                            assert 60 < max(column[y - 2:y + 3]) < 255  # above grid opacity, below full colour
                            assert "After the finish deadline" in chart._build_accessible_slot_summary(len(chart.prices) - 2)
                        chart.set_highlight_range(window.chart_prices[-1]["valid_from"], window.chart_prices[-1]["valid_to"])
                        adjustment.set_value(0)
                        adjustment.emit("changed")
                        x = chart.get_bar_start_x(len(window.chart_prices) - 1)
                        end = time.monotonic() + 0.5
                        while x >= adjustment.get_value() + adjustment.get_page_size() and time.monotonic() < end:
                            GLib.MainContext.default().iteration(False)
                            time.sleep(0.005)
                        assert adjustment.get_value() <= x < adjustment.get_value() + adjustment.get_page_size()
                        assert chart.on_key_pressed(None, Gdk.KEY_Home, 0, 0)
                        assert window.plan_comparison_start_time is not None
                        if width in (390, 1503):
                            end = time.monotonic() + 3
                            while not window.comparison_box.get_height() and time.monotonic() < end:
                                context.iteration(False)
                                time.sleep(0.005)
                            assert window.comparison_box.get_mapped() and window.comparison_row.get_title()
                        if width == 1503:
                            assert chart.grab_focus() and chart.has_focus()
                            selection = window.plan_comparison_start_time
                            for target, layout in ((390, "narrow"), (1503, "expanded")):
                                large = target == 1503
                                window.set_size_request(1503 if large else 320, 1002 if large else 320)
                                window.set_default_size(target, 1002 if large else 700)
                                end = time.monotonic() + layout_timeout
                                while time.monotonic() < end:
                                    while context.pending() and time.monotonic() < end:
                                        context.iteration(False)
                                    if (window.get_width() == target
                                            and window.plan_layout_view.get_layout_name() == layout
                                            and chart.get_mapped() and chart.has_focus()
                                            and window.comparison_box.get_mapped()):
                                        break
                                    time.sleep(0.005)
                                else:
                                    raise AssertionError((target, window.get_width(), window.get_focus(),
                                                          chart.get_mapped(), window.plan_layout_view.get_layout_name()))
                                assert window.plan_comparison_start_time == selection and chart.selected_index == 0
                        assert chart.on_key_pressed(None, Gdk.KEY_Escape, 0, 0)
                        assert window.plan_comparison_start_time is None and chart.selected_index == -1
                        assert not window.comparison_box.get_visible()
                        spin = window.duration_spin_button
                        initial = spin.get_value()
                        assert spin.on_key_pressed(None, Gdk.KEY_Home, 0, 0)
                        assert not spin.minus_button.get_sensitive()
                        assert spin.on_key_pressed(None, Gdk.KEY_End, 0, 0)
                        assert not spin.plus_button.get_sensitive()
                        assert window.best_slot_start_time is None and window._plan_timer_id is None
                        assert "Finish within" in window.best_slot_message_row.get_title()
                        spin.set_value(initial)

                if width == 390:
                    application.activate_action("show-help-overlay", None)
                    shortcuts = window.get_visible_dialog()
                    assert isinstance(shortcuts, Adw.ShortcutsDialog)
                    shortcuts.force_close()

                # Exercise an actual one-shot clock callback and re-arm it.
                window._next_price_refresh_at = datetime.now(UTC) + timedelta(milliseconds=100)
                with patch.object(window, "_on_data_fetch_timer") as due:
                    window.schedule_next_ui_update()
                    deadline = time.monotonic() + 2
                    while not due.called and time.monotonic() < deadline:
                        GLib.MainContext.default().iteration(False)
                        time.sleep(0.005)
                    assert due.called and window._ui_update_timer_id
                prior = window._fetch_generation
                settings.set_string("selected-tariff-code", f"E-1R-AGILE-SMOKE-{width}-A")
                assert not window.all_prices and window.best_slot_start_time is None
                window._apply_processed_prices(prices, prior, start)
                assert not window.price_chart.prices and not window.plan_price_chart.prices
                window._show_error_if_current("Offline", window._fetch_generation, True)
                assert window.current_price_data is None
                window._show_price_setup_issue("Check tariff", "Choose another tariff")
                window.update_current_price()
                assert window.price_summary_title == "Check tariff"
                assert not errors, errors
                print(f"GTK startup and populated workspaces passed at {window.get_width()} pixels")
            finally:
                window.destroy()

    with patch.object(PreferencesDialog, "load_tariffs_and_regions"), \
            patch("src.ui.preferences_window.get_api_key_async"):
        preferences = PreferencesDialog(settings=settings)
    with patch.object(preferences, "_save_api_key_entry") as save:
        preferences.auto_detect_button.emit("activated")
        save.assert_called_once_with(preferences._start_auto_detect_after_save)
        preferences.auto_detect_button.set_sensitive(True)
    settings.set_string("selected-region-code", "_A")
    region_index = preferences.all_regions.index(preferences.REGION_CODE_TO_NAME["_A"])
    preferences.region_row.set_selected(region_index)
    preferences.tariff_row.set_model(Gtk.StringList.new(["Old first", "Old second"]))
    preferences.tariff_row.set_selected(1)
    preferences.region_to_tariffs = {
        "_A": [
            {"full_name": "First tariff", "code": "E-1R-AGILE-FIRST-A"},
            {"full_name": "Saved tariff", "code": "E-1R-AGILE-SAVED-A"},
        ],
    }
    settings.set_string("selected-tariff-code", "E-1R-AGILE-SAVED-A")
    preferences._update_tariff_dropdown_for_region()
    assert preferences.tariff_row.get_selected() == 1
    assert settings.get_string("selected-tariff-code") == "E-1R-AGILE-SAVED-A"
    assert not errors, errors
    print("GTK Preferences preserves the selected tariff when replacing its model")

    catalogue = {
        "_A": [{"full_name": "Current tariff", "code": "E-1R-AGILE-CURRENT-A"}],
        "_B": [{"full_name": "Current tariff", "code": "E-1R-AGILE-CURRENT-B"}],
    }
    settings.set_string("selected-tariff-code", "E-1R-AGILE-HISTORIC-A")
    preferences._apply_tariff_data(catalogue, preferences._load_generation)
    assert preferences.tariff_row.get_selected() == 1
    assert settings.get_string("selected-tariff-code") == "E-1R-AGILE-HISTORIC-A"
    with patch.object(preferences, "load_tariffs_and_regions"):
        preferences._apply_auto_detected_tariff("E-1R-AGILE-ACCOUNT-A", "_A", "AGILE")
    preferences._apply_tariff_data(catalogue, preferences._load_generation)
    assert preferences.tariff_row.get_selected() == 1
    assert settings.get_string("selected-tariff-code") == "E-1R-AGILE-ACCOUNT-A"
    preferences.tariff_row.set_selected(0)
    assert settings.get_string("selected-tariff-code") == "E-1R-AGILE-CURRENT-A"
    preferences.tariff_row.set_selected(1)
    preferences.region_row.set_selected(preferences.all_regions.index(preferences.REGION_CODE_TO_NAME["_B"]))
    assert settings.get_string("selected-tariff-code") == "E-1R-AGILE-CURRENT-B"
    preferences.region_row.set_selected(preferences.all_regions.index(preferences.REGION_CODE_TO_NAME["_C"]))
    assert settings.get_string("selected-tariff-code") == ""

    with patch.object(SetupWindow, "load_tariffs_and_regions") as load, patch("src.ui.setup_window.get_api_key_async") as lookup:
        saved = settings.get_string("selected-tariff-code")
        draft = MainWindow._draft_settings()
        setup = SetupWindow(settings=draft, parent=None)
        load.assert_not_called()
        assert isinstance(setup.stack.get_visible_child(), Gtk.ScrolledWindow)
        assert not setup.account_status.get_visible()
        setup.validate_button.emit("clicked")
        assert setup.account_status.get_visible()
        setup.account_status.set_label("")
        assert not setup.account_status.get_visible()
        setup._show_manual_page(None)
        setup._apply_tariff_data(catalogue, setup._load_generation)
        setup.on_back_clicked(None)
        lookup.assert_not_called()
        setup.on_close_request(setup)
        setup.destroy()
        assert settings.get_string("selected-tariff-code") == saved
    settings.set_string("selected-region-code", "")
    settings.set_string("selected-tariff-code", "E-1R-AGILE-HISTORIC-B")
    with patch.object(SetupWindow, "load_tariffs_and_regions"), patch("src.ui.setup_window.get_api_key_async"):
        setup = SetupWindow(settings=settings, parent=None)
        try:
            setup._apply_tariff_data(catalogue, setup._load_generation)
            assert setup.tariff_row.get_selected() == 1
            assert settings.get_string("selected-region-code") == "_B"
            assert settings.get_string("selected-tariff-code") == "E-1R-AGILE-HISTORIC-B"
            setup.tariff_row.set_selected(0)
            assert settings.get_string("selected-tariff-code") == "E-1R-AGILE-CURRENT-B"
            setup.tariff_row.set_selected(1)
            setup.tariff_type_row.set_selected(setup.TARIFF_TYPES.index("Go"))
            setup._apply_tariff_data(
                {"_B": [{"full_name": "Go tariff", "code": "E-1R-GO-CURRENT-B"}]}, setup._load_generation,
            )
            assert settings.get_string("selected-tariff-type") == "GO"
            assert settings.get_string("selected-tariff-code") == "E-1R-GO-CURRENT-B"
        finally:
            setup.destroy()
    assert not errors, errors
    print("GTK Preferences and Setup preserve historic tariffs and accept deliberate changes")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("resource", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="agile-startup-") as task_dir:
        task_path = Path(task_dir)
        schemas = task_path / "schemas"
        schemas.mkdir()
        shutil.copy(Path(__file__).resolve().parents[1] / "data/com.nedrichards.octopusagile.gschema.xml", schemas)
        subprocess.run(["glib-compile-schemas", str(schemas)], check=True)
        os.environ.update(GSETTINGS_BACKEND="memory", GSETTINGS_SCHEMA_DIR=str(schemas),
                          XDG_RUNTIME_DIR=task_dir, XDG_CACHE_HOME=str(task_path / "cache"),
                          GDK_BACKEND="broadway", BROADWAY_DISPLAY=":1", GSK_RENDERER="cairo")
        with (task_path / "display.log").open("w+") as log:
            display = subprocess.Popen(["gtk4-broadwayd", "--unixsocket", str(task_path / "http.socket"), ":1"],
                                       stdout=log, stderr=log)
            try:
                deadline = time.monotonic() + 5
                while not (task_path / "broadway2.socket").exists():
                    if display.poll() is not None or time.monotonic() >= deadline:
                        log.seek(0)
                        raise RuntimeError(f"Headless GTK display failed: {log.read()}")
                    time.sleep(0.02)
                smoke(args.resource.resolve())
            finally:
                display.terminate()
                display.wait(timeout=5)


if __name__ == "__main__":
    main()
