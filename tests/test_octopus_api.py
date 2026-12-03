import unittest
from unittest.mock import Mock, patch

from src.octopus_api import OctopusApiError, get_json


class OctopusApiTests(unittest.TestCase):
    @patch("src.octopus_api.get_api_key")
    @patch("src.octopus_api.requests.get")
    def test_candidate_key_is_used_without_reading_the_saved_key(self, request, keyring):
        request.return_value.status_code = 200
        request.return_value.json.return_value = {}
        get_json("https://api.octopus.energy/v1/accounts/A-EXAMPLE/", api_key="candidate")
        keyring.assert_not_called()
        self.assertEqual(request.call_args.kwargs["auth"].username, "candidate")

    @patch("src.octopus_api.requests.get")
    def test_candidate_key_is_never_sent_to_an_untrusted_host(self, request):
        with self.assertRaisesRegex(OctopusApiError, "untrusted API URL"):
            get_json("https://example.test/page-2", api_key="candidate")
        request.assert_not_called()

    @patch("src.octopus_api.requests.get")
    @patch("src.octopus_api.get_api_key", return_value="secret-key")
    def test_authenticated_requests_reject_untrusted_pagination_hosts(self, _get_api_key, request_get):
        with self.assertRaisesRegex(OctopusApiError, "untrusted API URL"):
            get_json("https://example.test/page-2", use_api_key=True)

        request_get.assert_not_called()

    @patch("src.octopus_api.requests.get")
    @patch("src.octopus_api.get_api_key", return_value="secret-key")
    def test_authenticated_requests_accept_the_octopus_api_origin(self, _get_api_key, request_get):
        response = Mock(status_code=200)
        response.raise_for_status.return_value = None
        response.json.return_value = {"results": []}
        request_get.return_value = response

        self.assertEqual(
            get_json("https://api.octopus.energy/v1/products/", use_api_key=True),
            {"results": []},
        )

    @patch("src.octopus_api.requests.get")
    def test_invalid_json_is_reported_as_an_api_error(self, request_get):
        response = Mock(status_code=200)
        response.raise_for_status.return_value = None
        response.json.side_effect = ValueError("bad json")
        request_get.return_value = response

        with self.assertRaisesRegex(OctopusApiError, "invalid JSON"):
            get_json("https://api.octopus.energy/v1/products/")

    @patch("src.octopus_api.requests.get")
    def test_http_error_logs_do_not_include_sensitive_url_paths(self, request_get):
        response = Mock(status_code=410)
        response.raise_for_status.side_effect = __import__("requests").exceptions.HTTPError()
        response.json.return_value = {"detail": "Not found"}
        request_get.return_value = response
        for path, request_type in (
            ("accounts/A-SECRET", "account"),
            ("electricity-meter-points/SECRET/meters/SECRET/consumption", "consumption"),
            ("products/SECRET/electricity-tariffs/SECRET/standard-unit-rates", "standard-unit-rates"),
            ("products/SECRET/electricity-tariffs/SECRET/standing-charges", "standing-charges"),
        ):
            with (
                self.subTest(request_type=request_type),
                self.assertLogs("src.octopus_api", level="ERROR") as logs,
                self.assertRaises(OctopusApiError),
            ):
                get_json(f"https://api.octopus.energy/v1/{path}/?private=SECRET")

            self.assertIn(f"status=410 request={request_type}", logs.output[0])
            self.assertNotIn("SECRET", logs.output[0])


if __name__ == "__main__":
    unittest.main()
