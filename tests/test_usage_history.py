import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import ANY, patch
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.octopus_api import OctopusApiError
from src.price_bands import PRICE_BAND_VERSION
from src.usage_history import (
    USAGE_CACHE_VERSION,
    MeterSamples,
    fetch_all_consumption_pages,
    fetch_all_tariff_pages,
    fetch_daily_usage_archive,
    fetch_historical_unit_rates,
    fetch_recent_usage_samples,
    get_account_data,
    get_usage_archive_refresh_start,
    get_usage_refresh_start,
    merge_usage_history,
    recheck_dual_register_costs,
    refresh_recent_usage_samples,
)
from src.usage_seasonality import USAGE_ARCHIVE_DAYS


class UsageHistoryTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 7, 25, 12, 0, tzinfo=UTC)

    def test_fetch_historical_unit_rates_expands_dual_register_tariff(self):
        period_start = datetime(2026, 5, 13, 0, 0, tzinfo=UTC)
        period_end = datetime(2026, 5, 13, 1, 0, tzinfo=UTC)
        day_rates = [{
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_to": None,
            "value_inc_vat": 30.0,
        }]
        night_rates = [{
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_to": None,
            "value_inc_vat": 10.0,
        }]

        with patch("src.usage_history.fetch_historical_tariff_records") as fetch_records:
            fetch_records.side_effect = [
                day_rates,
                night_rates,
            ]

            rates = fetch_historical_unit_rates("PRODUCT", "E-2R-PRODUCT-H", period_start, period_end)

        self.assertEqual([rate["value_inc_vat"] for rate in rates], [30.0, 10.0])
        self.assertEqual(fetch_records.call_count, 2)
        self.assertEqual(fetch_records.call_args_list[0].args[2], "day-unit-rates")
        self.assertEqual(fetch_records.call_args_list[1].args[2], "night-unit-rates")

    def test_unrecognised_register_still_honours_dual_response(self):
        start = datetime(2026, 4, 1, tzinfo=UTC)
        with patch("src.usage_history.fetch_historical_tariff_records", side_effect=[
            OctopusApiError("This tariff has day and night rates."), [], [],
        ]) as records:
            self.assertEqual(fetch_historical_unit_rates("PRODUCT", "UNKNOWN", start, start + timedelta(hours=1)), [])
        self.assertEqual([call.args[2] for call in records.call_args_list],
                         ["standard-unit-rates", "day-unit-rates", "night-unit-rates"])

    def test_historical_dual_register_rates_respect_validity_transitions_and_gaps(self):
        period_start = datetime(2026, 4, 1, 0, 0, tzinfo=UTC)
        period_end = datetime(2026, 4, 1, 2, 30, tzinfo=UTC)
        day_rates = [{
            "valid_from": "2026-01-01T00:00:00Z",
            "valid_to": None,
            "value_inc_vat": 30.0,
        }]
        night_rates = [
            {"valid_from": "2026-04-01T02:00:00Z", "valid_to": None, "value_inc_vat": 8.0},
            {"valid_from": "2026-04-01T01:00:00Z", "valid_to": "2026-04-01T01:30:00Z", "value_inc_vat": 9.0},
            {"valid_from": "2026-01-01T00:00:00Z", "valid_to": "2026-04-01T01:00:00Z", "value_inc_vat": 12.0},
        ]

        with patch("src.usage_history.fetch_historical_tariff_records", side_effect=[
            day_rates,
            night_rates,
        ]):
            rates = fetch_historical_unit_rates("PRODUCT", "E-2R-PRODUCT-H", period_start, period_end)

        self.assertEqual([(rate["valid_from"], rate["value_inc_vat"]) for rate in rates], [
            ("2026-04-01T00:00:00Z", 30.0),
            ("2026-04-01T00:30:00Z", 12.0),
            ("2026-04-01T01:00:00Z", 9.0),
            ("2026-04-01T02:00:00Z", 8.0),
        ])

    def test_existing_dual_register_costs_are_rechecked_once_for_the_selected_meter(self):
        now = datetime(2026, 4, 3, 12, tzinfo=UTC)
        affected = {"date": "2026-04-01", "kwh": 10, "sample_count": 48, "energy_cost_gbp": 1.2}
        unaffected = {**affected, "date": "2026-04-02"}
        cached = {
            "meter_identity": "meter",
            "daily_usage_archive": [affected, unaffected],
            "daily_costs": [affected, unaffected],
        }
        account = {"properties": [{"electricity_meter_points": [{
            "mpan": "123",
            "agreements": [{
                "tariff_code": "E-2R-PRODUCT-H",
                "valid_from": "2026-04-01T00:00:00+01:00",
                "valid_to": "2026-04-02T00:00:00+01:00",
            }],
        }]}]}
        corrected = {**affected, "energy_cost_gbp": 1.1, "missing_rate_count": 1}
        with patch("src.usage_history._fetch_usage_samples", return_value=MeterSamples([])):
            self.assertIs(recheck_dual_register_costs(account, cached, cached, "123", now), cached)
        with patch("src.usage_history._fetch_usage_samples", side_effect=OctopusApiError("Unavailable")), \
                self.assertRaises(OctopusApiError):
            recheck_dual_register_costs(account, cached, cached, "123", now)
        self.assertEqual(cached["daily_costs"], [affected, unaffected])
        self.assertNotIn("dual_register_costs_rechecked", cached)
        with (
            patch("src.usage_history._fetch_usage_samples", return_value=MeterSamples([{}])) as fetch,
            patch("src.usage_history.build_historical_usage_costs", return_value=[corrected]),
        ):
            self.assertTrue(recheck_dual_register_costs(
                account, cached, cached, "other-meter", now,
            )["dual_register_costs_rechecked"])
            fetch.assert_not_called()

            result = recheck_dual_register_costs(account, cached, cached, "123", now)
            self.assertEqual(result["daily_usage_archive"], [corrected, unaffected])
            self.assertEqual(result["daily_costs"], [corrected, unaffected])
            self.assertTrue(result["dual_register_costs_rechecked"])
            self.assertIs(recheck_dual_register_costs(account, result, result, "123", now), result)
            fetch.assert_called_once_with(
                account, datetime(2026, 3, 31, 23, tzinfo=UTC), datetime(2026, 4, 1, 23, tzinfo=UTC),
                meter_identity="meter",
            )

    def test_fetch_all_tariff_pages_preserves_paginated_api_order(self):
        with patch("src.usage_history.get_json") as get_json:
            get_json.side_effect = [
                {
                    "results": [
                        {"valid_from": "2026-03-20T01:00:00Z", "value_inc_vat": 30.0},
                        {"valid_from": "2026-03-20T00:30:00Z", "value_inc_vat": 20.0},
                    ],
                    "next": "https://example.test/page-2",
                },
                {
                    "results": [
                        {"valid_from": "2026-03-20T00:00:00Z", "value_inc_vat": 10.0},
                    ],
                    "next": None,
                },
            ]

            records = fetch_all_tariff_pages("https://example.test/page-1")

        self.assertEqual(
            [record["valid_from"] for record in records],
            [
                "2026-03-20T01:00:00Z",
                "2026-03-20T00:30:00Z",
                "2026-03-20T00:00:00Z",
            ],
        )
        self.assertEqual(get_json.call_count, 2)
        self.assertEqual(
            get_json.call_args_list[0].kwargs,
            {"use_api_key": True, "timeout": 10, "session": ANY},
        )
        self.assertIs(
            get_json.call_args_list[0].kwargs["session"],
            get_json.call_args_list[1].kwargs["session"],
        )

    def test_incremental_refresh_overlaps_latest_cached_sample_by_seven_days(self):
        cached_data = {
            "samples": [{"interval_start": "2026-07-24T10:30:00Z"}],
            "daily_costs": [],
            "daily_usage_archive": [],
            "cache_version": USAGE_CACHE_VERSION,
            "price_band_version": PRICE_BAND_VERSION,
        }

        refresh_start = get_usage_refresh_start(cached_data, self.now)

        self.assertEqual(refresh_start, datetime(2026, 7, 16, 23, 0, tzinfo=UTC))

    def test_incompatible_cache_falls_back_to_full_history_window(self):
        cached_data = {
            "samples": [{"interval_start": "2026-07-24T10:30:00Z"}],
            "daily_costs": [],
            "daily_usage_archive": [],
            "cache_version": USAGE_CACHE_VERSION,
            "price_band_version": "old",
        }

        refresh_start = get_usage_refresh_start(cached_data, self.now)

        self.assertEqual(refresh_start, self.now - timedelta(days=120))

    def test_older_cache_schema_falls_back_to_full_history_window(self):
        cached_data = {
            "samples": [{"interval_start": "2026-07-24T10:30:00Z"}],
            "daily_costs": [],
            "daily_usage_archive": [],
            "cache_version": USAGE_CACHE_VERSION - 1,
            "price_band_version": PRICE_BAND_VERSION,
        }

        self.assertEqual(
            get_usage_refresh_start(cached_data, self.now),
            self.now - timedelta(days=120),
        )

    @patch("src.usage_history.get_json")
    def test_account_numbers_are_validated_before_authenticated_requests(self, get_json):
        with self.assertRaisesRegex(OctopusApiError, "format is invalid"):
            get_account_data("../../products")

        get_json.assert_not_called()

    def test_paginated_fetch_rejects_repeated_urls(self):
        with patch("src.usage_history.get_json") as get_json:
            get_json.return_value = {"results": [], "next": "https://api.octopus.energy/repeated"}

            with self.assertRaisesRegex(OctopusApiError, "repeated pagination URL"):
                fetch_all_tariff_pages("https://api.octopus.energy/repeated")

    def test_merge_replaces_overlap_and_prunes_samples_outside_history_window(self):
        cached_data = {
            "samples": [
                {"interval_start": "2026-03-20T11:30:00Z", "consumption": 0.1},
                {"interval_start": "2026-07-24T10:30:00Z", "consumption": 0.2},
            ],
            "daily_costs": [
                {"date": "2026-03-20", "kwh": 1.0},
                {"date": "2026-07-24", "kwh": 2.0},
            ],
            "daily_usage_archive": [{"date": "2026-07-24", "kwh": 2.0}],
            "cache_version": USAGE_CACHE_VERSION,
            "price_band_version": PRICE_BAND_VERSION,
        }
        fresh_samples = [
            {"interval_start": "2026-07-24T10:30:00Z", "consumption": 0.3},
            {"interval_start": "2026-07-24T11:00:00Z", "consumption": 0.4},
        ]
        fresh_daily_costs = [{"date": "2026-07-24", "kwh": 0.7, "sample_count": 2}]

        merged = merge_usage_history(cached_data, fresh_samples, fresh_daily_costs, self.now)

        self.assertEqual(
            merged["samples"],
            [
                {"interval_start": "2026-07-24T10:30:00Z", "consumption": 0.3},
                {"interval_start": "2026-07-24T11:00:00Z", "consumption": 0.4},
            ],
        )
        self.assertEqual(merged["daily_costs"], fresh_daily_costs)
        self.assertEqual(merged["cache_version"], USAGE_CACHE_VERSION)
        self.assertEqual(merged["price_band_version"], PRICE_BAND_VERSION)

    def test_merge_invalidates_costs_when_readings_change_and_rates_fail(self):
        cached_daily_costs = [{"date": "2026-07-24", "kwh": 2.0}]
        cached_data = {
            "samples": [{"interval_start": "2026-07-24T10:30:00Z", "consumption": 0.2}],
            "daily_costs": cached_daily_costs,
            "daily_usage_archive": [{"date": "2026-07-24", "kwh": 2.0}],
            "cache_version": USAGE_CACHE_VERSION,
            "price_band_version": PRICE_BAND_VERSION,
        }

        merged = merge_usage_history(
            cached_data,
            [{"interval_start": "2026-07-24T11:00:00Z", "consumption": 0.4}],
            None,
            self.now,
        )

        self.assertEqual(merged["daily_costs"], [])

    def test_zero_correction_invalidates_stale_recent_cost_but_preserves_stronger_archive(self):
        known = {"interval_start": "2026-07-24T10:30:00Z", "consumption": 0.2}
        corrected = {"interval_start": "2026-07-24T11:00:00Z", "consumption": 0.0}
        complete_day = {"date": "2026-07-24", "kwh": 2.0, "sample_count": 48,
                        "energy_cost_gbp": 0.5, "standing_charge_gbp": 0.4, "total_cost_gbp": 0.9}
        cached = merge_usage_history(
            None, [known, {**corrected, "consumption": 0.3}], [complete_day], self.now,
            fresh_daily_archive=[complete_day],
        )
        incomplete_day = {**complete_day, "sample_count": 1, "kwh": 0.0, "energy_cost_gbp": 0.0,
                          "standing_charge_gbp": None, "total_cost_gbp": None}

        merged = merge_usage_history(
            cached, [{"interval_start": known["interval_start"]}, corrected], [incomplete_day], self.now,
            fresh_daily_archive=[incomplete_day],
        )

        self.assertEqual(merged["samples"], [known, corrected])
        self.assertEqual(merged["daily_costs"], [])
        self.assertEqual(merged["daily_usage_archive"], cached["daily_usage_archive"])

    def test_complete_refresh_can_replace_previous_cost_with_a_zero_correction(self):
        sample = {"interval_start": "2026-07-24T10:30:00Z", "consumption": 0.0}
        complete = {"date": "2026-07-24", "kwh": 2.0, "sample_count": 48, "energy_cost_gbp": 0.5}
        corrected = {**complete, "energy_cost_gbp": 0.0}
        cached = merge_usage_history(None, [{**sample, "consumption": 2.0}], [complete], self.now)

        merged = merge_usage_history(cached, [sample], [corrected], self.now)

        self.assertEqual(merged["daily_costs"], [corrected])

    def test_archive_refresh_overlaps_latest_grouped_day(self):
        cached_data = {
            "cost_archive_backfilled": True,
            "samples": [],
            "daily_costs": [],
            "daily_usage_archive": [{"date": "2026-07-24", "kwh": 2.0}],
            "cache_version": USAGE_CACHE_VERSION,
            "price_band_version": PRICE_BAND_VERSION,
        }

        refresh_start = get_usage_archive_refresh_start(cached_data, self.now)

        self.assertEqual(refresh_start, datetime(2026, 7, 16, 23, 0, tzinfo=UTC))

    def test_consumption_only_archive_gets_full_cost_backfill(self):
        cached_data = {
            "samples": [], "daily_costs": [],
            "daily_usage_archive": [{"date": "2026-07-24", "kwh": 2}],
            "cache_version": USAGE_CACHE_VERSION, "price_band_version": PRICE_BAND_VERSION,
        }
        self.assertEqual(get_usage_archive_refresh_start(cached_data, self.now),
                         self.now - timedelta(days=USAGE_ARCHIVE_DAYS))
        merged = merge_usage_history(cached_data, [], [], self.now, fresh_daily_archive=[])
        self.assertTrue(merged["cost_archive_backfilled"])

    def test_daily_archive_matches_half_hour_costs(self):
        account_data = {
            "properties": [{
                "electricity_meter_points": [{
                    "mpan": "test-mpan",
                    "agreements": [{"valid_from": "2025-01-01T00:00:00Z"}],
                    "meters": [{"serial_number": "test-serial"}],
                }],
            }],
        }
        grouped = [{
            "interval_start": "2026-07-24T00:00:00+01:00",
            "interval_end": "2026-07-24T00:30:00+01:00",
            "consumption": 8.5,
        }]

        costs = [{"date": "2026-07-24", "energy_cost_gbp": 1.2, "matched_kwh": 8.5,
                  "sample_count": 1, "missing_rate_count": 0}]
        with (patch("src.usage_history.fetch_all_consumption_pages", return_value=grouped) as fetch,
              patch("src.usage_history.build_historical_usage_costs", return_value=costs)):
            archive = fetch_daily_usage_archive(account_data, now=self.now)

        query = parse_qs(urlparse(fetch.call_args.args[0]).query)
        self.assertNotIn("group_by", query)
        self.assertEqual(
            query["period_from"],
            [(self.now - timedelta(days=USAGE_ARCHIVE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")],
        )
        self.assertEqual(archive, [dict(costs[0], kwh=8.5)])

    def test_meter_change_refetches_full_recent_window_without_old_cache(self):
        cached_data = {
            "samples": [{"interval_start": "2026-07-24T10:30:00Z"}],
            "daily_costs": [],
            "daily_usage_archive": [],
            "meter_identity": "previous-meter",
            "cache_version": USAGE_CACHE_VERSION,
            "price_band_version": PRICE_BAND_VERSION,
        }
        samples = [{"interval_start": "2026-07-24T10:30:00Z", "consumption": 1.0}]
        with patch("src.usage_history.fetch_all_consumption_pages", return_value=samples) as fetch:
            compatible, batch = refresh_recent_usage_samples(self.account_with_meter(), cached_data, self.now)

        self.assertIsNone(compatible)
        self.assertEqual(batch.samples, samples)
        self.assertNotIn("test-serial", batch.meter_identity)
        self.assertEqual(fetch.call_count, 2)
        query = parse_qs(urlparse(fetch.call_args.args[0]).query)
        self.assertEqual(query["period_from"], ["2026-03-27T12:00:00Z"])

    def test_single_meter_legacy_cache_can_be_reused(self):
        cached_data = merge_usage_history(
            None, [{"interval_start": "2026-07-24T10:30:00Z", "consumption": 1.0}], [], self.now,
        )
        with patch("src.usage_history.fetch_all_consumption_pages", return_value=[{"consumption": 1.0}]) as fetch:
            compatible, batch = refresh_recent_usage_samples(self.account_with_meter(), cached_data, self.now)

        self.assertEqual(compatible["samples"], cached_data["samples"])
        self.assertEqual(compatible["meter_identity"], batch.meter_identity)
        fetch.assert_called_once()

    def test_archive_uses_selected_meter_and_its_tariff(self):
        account = self.account_with_meter()
        point = account["properties"][0]["electricity_meter_points"][0]
        point["meters"].append({"serial_number": "other-serial"})
        point["agreements"][0]["tariff_code"] = "E-1R-TEST-A"
        account["properties"][0]["electricity_meter_points"].append({
            "mpan": "other-mpan",
            "agreements": [{"valid_from": "2025-01-01T00:00:00Z", "tariff_code": "E-1R-OTHER-A"}],
            "meters": [{"serial_number": "third-serial"}],
        })
        samples = [{"interval_start": "2026-07-24T10:30:00Z", "consumption": 1.0}]
        with patch("src.usage_history.fetch_all_consumption_pages", side_effect=[samples, []]):
            batch = fetch_recent_usage_samples(account, now=self.now)
        with (
            patch("src.usage_history.fetch_all_consumption_pages", return_value=samples) as fetch,
            patch("src.usage_history.fetch_historical_unit_rates", return_value=[]) as rates,
            patch("src.usage_history.fetch_historical_tariff_records", return_value=[]),
        ):
            archive = fetch_daily_usage_archive(account, now=self.now, meter_identity=batch.meter_identity)

        fetch.assert_called_once()
        self.assertIn("/test-mpan/meters/test-serial/", fetch.call_args.args[0])
        rates.assert_called_once()
        self.assertEqual(rates.call_args.args[1], "E-1R-TEST-A")
        self.assertEqual(archive[0]["sample_count"], 1)

    def test_cached_meter_error_cannot_switch_to_a_fallback_meter(self):
        account = self.account_with_meter()
        samples = [{"interval_start": "2026-07-24T10:30:00Z", "consumption": 1.0}]
        with patch("src.usage_history.fetch_all_consumption_pages", return_value=samples):
            batch = fetch_recent_usage_samples(account, now=self.now)
        cached = merge_usage_history(None, samples, [], self.now, meter_identity=batch.meter_identity)
        point = account["properties"][0]["electricity_meter_points"][0]
        point["meters"].insert(0, {"serial_number": "fallback-serial"})
        with (
            patch("src.usage_history.fetch_all_consumption_pages", side_effect=[samples, OctopusApiError("retry")]),
            self.assertRaisesRegex(OctopusApiError, "retry"),
        ):
            refresh_recent_usage_samples(account, cached, self.now)
        self.assertEqual(cached["meter_identity"], batch.meter_identity)
        self.assertEqual(cached["samples"], samples)

    def test_consumption_error_is_not_reported_as_an_empty_meter(self):
        account = self.account_with_meter()
        with patch("src.usage_history.fetch_all_consumption_pages", side_effect=OctopusApiError("failed")), \
             self.assertRaisesRegex(OctopusApiError, "failed"):
            fetch_recent_usage_samples(account, now=self.now)

    def test_gone_meter_does_not_hide_readings_from_another_meter(self):
        account = self.account_with_meter()
        account["properties"][0]["electricity_meter_points"][0]["meters"].insert(
            0, {"serial_number": "unavailable-serial"},
        )
        samples = [{"consumption": 1.0}]
        with patch("src.usage_history.get_json", side_effect=[
            OctopusApiError("Gone", status_code=410), {"results": samples},
        ]) as fetch:
            batch = fetch_recent_usage_samples(account, now=self.now)

        self.assertEqual(batch.samples, samples)
        self.assertIn("/meters/test-serial/", fetch.call_args.args[0])

    def test_gone_later_page_still_fails_meter_selection(self):
        account = self.account_with_meter()
        account["properties"][0]["electricity_meter_points"][0]["meters"].append(
            {"serial_number": "fallback-serial"},
        )
        with (
            patch("src.usage_history.get_json", side_effect=[
                {"results": [{"consumption": 1.0}], "next": "https://api.octopus.energy/next"},
                OctopusApiError("Gone", status_code=410),
            ]) as fetch,
            self.assertRaisesRegex(OctopusApiError, "Gone"),
        ):
            fetch_recent_usage_samples(account, now=self.now)
        self.assertEqual(fetch.call_count, 2)

    def test_consumption_pagination_rejects_invalid_payload(self):
        for response in ({}, {"results": [None]}, {"results": [], "next": []}):
            with (
                self.subTest(response=response),
                patch("src.usage_history.get_json", return_value=response),
                self.assertRaises(OctopusApiError),
            ):
                fetch_all_consumption_pages("https://api.octopus.energy/test")

    def account_with_meter(self):
        return {
            "properties": [{
                "electricity_meter_points": [{
                    "mpan": "test-mpan",
                    "agreements": [{"valid_from": "2025-01-01T00:00:00Z"}],
                    "meters": [{"serial_number": "test-serial"}],
                }],
            }],
        }

    def test_fetch_recent_usage_uses_explicit_incremental_start(self):
        account_data = self.account_with_meter()
        refresh_start = datetime(2026, 7, 17, 10, 30, tzinfo=UTC)

        with patch("src.usage_history.fetch_all_consumption_pages", return_value=[{"consumption": 1.0}]) as fetch:
            samples = fetch_recent_usage_samples(account_data, period_from=refresh_start, now=self.now)

        query = parse_qs(urlparse(fetch.call_args.args[0]).query)
        self.assertEqual(samples.samples, [{"consumption": 1.0}])
        self.assertEqual(query["period_from"], ["2026-07-17T10:30:00Z"])


if __name__ == "__main__":
    unittest.main()
