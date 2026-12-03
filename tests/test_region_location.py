import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.region_location import (
    DNO_NAME_TO_REGION_CODE,
    OUTSIDE_UK_MESSAGE,
    REGION_CODE_TO_NAME,
    LocationPortal,
    bundled_region_codes,
    feature_region_code,
    find_region_for_coordinates,
    is_clearly_outside_uk,
    is_near_region_boundary,
    load_region_features,
    point_in_geometry,
)

DATA_PATH = Path(__file__).parents[1] / "data" / "gb-electricity-regions.geojson"


def feature(name, geometry):
    return {
        "type": "Feature",
        "properties": {"longname": name},
        "geometry": geometry,
    }


def polygon(*rings):
    return {"type": "Polygon", "coordinates": list(rings)}


class RegionLocationTests(unittest.TestCase):
    def test_bundled_boundaries_cover_every_expected_region_once(self):
        features = load_region_features(DATA_PATH)
        codes = [feature_region_code(item) for item in features]

        assert len(features) == 14
        assert all(code in REGION_CODE_TO_NAME for code in codes)
        assert len(codes) == len(set(codes))
        assert bundled_region_codes(features) == set(REGION_CODE_TO_NAME)
        assert set(DNO_NAME_TO_REGION_CODE.values()) == set(REGION_CODE_TO_NAME)

    def test_bundled_boundaries_match_representative_great_britain_locations(self):
        features = load_region_features(DATA_PATH)

        assert find_region_for_coordinates(51.5072, -0.1276, features) == "_C"  # London
        assert find_region_for_coordinates(54.9783, -1.6178, features) == "_F"  # Newcastle
        assert find_region_for_coordinates(51.4816, -3.1791, features) == "_K"  # Cardiff
        assert find_region_for_coordinates(55.9533, -3.1883, features) == "_N"  # Edinburgh
        assert find_region_for_coordinates(54.5973, -5.9301, features) is None  # Belfast

    def test_polygon_hole_and_boundary_are_not_matched(self):
        geometry = polygon(
            [[0, 0], [4, 0], [4, 4], [0, 4], [0, 0]],
            [[1, 1], [3, 1], [3, 3], [1, 3], [1, 1]],
        )

        assert point_in_geometry(0.5, 0.5, geometry)
        assert not point_in_geometry(2, 2, geometry)
        assert not point_in_geometry(1, 2, geometry)

    def test_multipolygon_is_matched_and_unmapped_features_are_ignored(self):
        geometry = {
            "type": "MultiPolygon",
            "coordinates": [
                [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
                [[[3, 3], [4, 3], [4, 4], [3, 4], [3, 3]]],
            ],
        }
        features = [feature("UKPN (East)", geometry), feature("Unknown DNO", geometry)]

        assert find_region_for_coordinates(3.5, 3.5, features) == "_A"
        assert find_region_for_coordinates(2, 2, features) is None

    def test_invalid_coordinates_and_ambiguous_accuracy_do_not_claim_a_region(self):
        features = [feature("UKPN (East)", polygon([[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]))]

        assert find_region_for_coordinates(91, 0, features) is None
        assert find_region_for_coordinates(float("nan"), 0, features) is None
        assert is_near_region_boundary(1, 0.00001, 10, features)
        assert not is_near_region_boundary(1, 1, 10, features)

    def test_clearly_overseas_locations_get_a_distinct_uk_message(self):
        assert is_clearly_outside_uk(40.7128, -74.0060)  # New York
        assert is_clearly_outside_uk(48.8566, 2.3522)  # Paris
        assert not is_clearly_outside_uk(54.5973, -5.9301)  # Northern Ireland: unsupported, but UK
        assert not is_clearly_outside_uk(float("nan"), 0)
        assert "outside the UK" in OUTSIDE_UK_MESSAGE

    def test_location_portal_reports_the_distinct_message_for_an_overseas_fix(self):
        messages = []
        portal = LocationPortal(lambda _region: None, messages.append)
        portal.session_path = "/test/session"

        class Parameters:
            @staticmethod
            def unpack():
                return "/test/session", {"Latitude": 40.7128, "Longitude": -74.0060}

        portal._on_location_signal(None, None, "LocationUpdated", Parameters())

        assert messages == [OUTSIDE_UK_MESSAGE]
        assert portal._finished

    def test_cancelling_a_portal_request_prevents_late_callbacks(self):
        portal = LocationPortal(lambda _region: None, lambda _message: None)

        portal.cancel()

        assert portal._finished

    def test_location_callback_defers_boundary_loading_to_one_worker(self):
        portal = LocationPortal(Mock(), Mock())
        portal.session_path = "/test/session"
        parameters = Mock()
        parameters.unpack.return_value = ("/test/session", {"Latitude": 51.5, "Longitude": -0.1})
        with patch("src.region_location.load_region_features") as load, \
                patch("src.region_location.threading.Thread") as thread:
            portal._on_location_signal(None, None, "LocationUpdated", parameters)
            portal._on_location_signal(None, None, "LocationUpdated", parameters)
            load.assert_not_called()
            thread.return_value.start.assert_called_once()

    def test_portal_proxy_creation_is_async_and_cancellation_discards_completion(self):
        portal = LocationPortal(Mock(), Mock())
        ready = Mock()
        with patch("src.region_location.Gio.DBusProxy.new_for_bus") as create, \
                patch("src.region_location.Gio.DBusProxy.new_for_bus_finish") as finish:
            portal._create_proxy("test.interface", "/test/object", ready)
            ready.assert_not_called()
            finish.assert_not_called()
            portal.cancel()
            create.call_args.args[7](None, Mock(), None)
            ready.assert_not_called()

    def test_cancel_closes_session_even_when_create_session_reply_arrives_late(self):
        portal = LocationPortal(Mock(), Mock())
        proxy = Mock()
        proxy.call_finish.return_value.unpack.return_value = ("/test/session",)
        portal.cancel()
        portal._on_create_session_finished(proxy, Mock(), None)

        call = proxy.get_connection.return_value.call.call_args
        self.assertEqual(call.args[1:4], ("/test/session", portal.SESSION_INTERFACE, "Close"))
        portal.on_error.assert_not_called()

    def test_immediate_denial_is_received_before_start_reply(self):
        portal = LocationPortal(Mock(), Mock())
        portal.proxy = Mock()
        portal.session_path = "/test/session"
        connection = portal.proxy.get_connection.return_value
        connection.get_unique_name.return_value = ":1.23"

        def start(method, arguments, *_args):
            self.assertEqual(method, "Start")
            token = arguments.unpack()[2]["handle_token"]
            subscription = connection.signal_subscribe.call_args.args
            path = f"{portal.OBJECT_PATH}/request/1_23/{token}"
            self.assertEqual(subscription[3], path)
            response = Mock()
            response.unpack.return_value = (1, {})
            subscription[6](connection, None, path, portal.REQUEST_INTERFACE, "Response", response)

        proxy = portal.proxy
        proxy.call.side_effect = start
        portal._on_session_proxy_ready(Mock())
        portal._on_start_finished(proxy, Mock(), None)

        portal.on_error.assert_called_once()
        connection.signal_unsubscribe.assert_called_once()
        self.assertEqual(connection.call.call_args.args[1:4], ("/test/session", portal.SESSION_INTERFACE, "Close"))
