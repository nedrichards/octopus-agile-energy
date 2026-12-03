import logging
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from gi.repository import GLib

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.main import LAUNCHABLE_MAIN_VIEWS, OctopusAgileApp, configure_logging


class ApplicationActivationTests(unittest.TestCase):
    @patch("src.main.get_application_id", return_value="com.example.AgileRates")
    def test_registers_the_tab_command_line_option(self, _get_application_id):
        application = OctopusAgileApp()

        self.assertIsNone(application._requested_main_view)

    def test_supported_command_line_tabs_match_the_workspaces(self):
        self.assertEqual(LAUNCHABLE_MAIN_VIEWS, {"prices", "plan", "usage"})
        self.assertEqual(OctopusAgileApp._validate_requested_main_view("usage"), "usage")
        self.assertIsNone(OctopusAgileApp._validate_requested_main_view("invalid"))

    @staticmethod
    def build_command_line(**options):
        command_line = Mock()
        command_line.get_options_dict.return_value = GLib.VariantDict.new(GLib.Variant("a{sv}", options))
        return command_line

    def test_rejects_unknown_and_empty_tabs_without_activating(self):
        for tab in ("invalid", ""):
            with self.subTest(tab=tab):
                application = SimpleNamespace(
                    _validate_requested_main_view=OctopusAgileApp._validate_requested_main_view,
                    activate=Mock(),
                )
                command_line = self.build_command_line(tab=GLib.Variant("s", tab))

                self.assertEqual(OctopusAgileApp.on_command_line(application, application, command_line), 2)
                command_line.printerr_literal.assert_called_once_with("--tab must be one of: prices, plan, usage\n")
                application.activate.assert_not_called()

    def test_opens_preferences_after_main_window_activation(self):
        application = Mock()
        command_line = self.build_command_line(preferences=GLib.Variant("b", True))

        self.assertEqual(OctopusAgileApp.on_command_line(application, application, command_line), 0)
        self.assertEqual(application.method_calls, [
            call.activate(),
            call.activate_action("preferences", None),
        ])

    def test_reuses_active_window(self):
        window = Mock()
        app = Mock()
        app.get_active_window.return_value = window
        application = SimpleNamespace(window=None)

        OctopusAgileApp.on_activate(application, app)

        self.assertIs(application.window, window)
        window.present.assert_called_once_with()

    def test_creates_window_when_none_is_active(self):
        app = Mock()
        app.get_active_window.return_value = None
        application = SimpleNamespace(window=None)
        window = Mock()

        with patch("src.main.MainWindow", return_value=window) as main_window:
            OctopusAgileApp.on_activate(application, app)

        main_window.assert_called_once_with(application=app)
        window.present.assert_called_once_with()


class LoggingTests(unittest.TestCase):
    @patch("src.main.is_development_build", return_value=True)
    @patch("src.main.logging.getLogger")
    @patch("src.main.logging.basicConfig")
    def test_development_logging_does_not_enable_dependency_debug_logs(
        self,
        basic_config,
        get_logger,
        _is_development_build,
    ):
        application_logger = Mock()
        get_logger.return_value = application_logger

        configure_logging()

        self.assertEqual(basic_config.call_args.kwargs["level"], logging.INFO)
        get_logger.assert_called_once_with("src")
        application_logger.setLevel.assert_called_once_with(logging.DEBUG)


if __name__ == "__main__":
    unittest.main()
