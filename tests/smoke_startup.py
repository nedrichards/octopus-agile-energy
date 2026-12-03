"""Construct and map real GTK workspaces on an isolated Broadway display."""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch


def smoke(resource_path):
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gio, GLib, Gtk

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from src.ui.main_window import MainWindow
    from src.ui.preferences_window import PreferencesDialog
    from src.ui.setup_window import SetupWindow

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
    errors = []
    sys.excepthook = lambda *error: errors.append(error)

    # Exercise real widget construction and layout without any service workers.
    with patch.object(MainWindow, "refresh_price"), \
            patch.object(MainWindow, "refresh_usage_history_background"), \
            patch.object(MainWindow, "_update_usage_insights"), \
            patch.object(MainWindow, "find_cheapest_slot"):
        window = MainWindow(application=application, initial_main_view="usage")
        try:
            window.present()
            for width in (390, 1100):
                window.set_default_size(width, 700)
                for view in ("prices", "plan", "usage"):
                    window.show_main_view(view)
                    end = time.monotonic() + 0.3
                    while time.monotonic() < end:
                        GLib.MainContext.default().iteration(False)
                        time.sleep(0.005)
                    assert window.main_view_stack.get_visible_child_name() == view
                    assert window.main_view_stack.get_visible_child().get_mapped(), view
                    assert not errors, errors
            print("GTK startup and all three workspaces passed at narrow and wide sizes")
        finally:
            window.destroy()

    with patch.object(PreferencesDialog, "load_tariffs_and_regions"), \
            patch("src.ui.preferences_window.get_api_key_async"):
        preferences = PreferencesDialog(settings=settings)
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
