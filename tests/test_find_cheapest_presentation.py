import os
import sys
import time
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from find_cheapest_presentation import (
    build_find_cheapest_presentation,
    build_fixed_start_presentation,
    format_duration,
    format_time_window,
)
from price_fixtures import AGILE_REGION_A_2025_05_25_PENCE, historical_agile_prices
from price_logic import find_cheapest_slot, find_cheapest_timer_slot


@contextmanager
def utc_process_timezone():
    old_tz = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    try:
        yield
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()


class FindCheapestPresentationTests(unittest.TestCase):
    def test_half_hour_run_omits_zero_hours(self):
        self.assertEqual(format_duration(0.5), "30m")

    def test_best_window_shows_both_local_dates_for_an_overnight_run(self):
        start = datetime(2025, 5, 25, 22, 30, tzinfo=UTC)
        end = datetime(2025, 5, 25, 23, 30, tzinfo=UTC)
        slot = {"start": start, "end": end, "average_price_gbp": 0.12}
        view = build_find_cheapest_presentation(slot, None, None, 1, start)
        self.assertEqual(view["best_window_text"], "Now · 23:30-00:30")
        self.assertEqual(view["best_window_dates"], "Sun 25 May – Mon 26 May")

    def test_repeated_autumn_window_is_unambiguous(self):
        start = datetime(2025, 10, 26, 0, 0, tzinfo=UTC)
        end = datetime(2025, 10, 26, 1, 0, tzinfo=UTC)

        self.assertEqual(
            format_time_window(start, end),
            "01:00 BST-01:00 GMT",
        )

    def test_builds_fixed_start_comparison_for_more_expensive_window(self):
        slot = {
            "start": datetime(2025, 5, 25, 15, 0, tzinfo=UTC),
            "end": datetime(2025, 5, 25, 16, 30, tzinfo=UTC),
            "average_price_gbp": 0.173,
        }

        with utc_process_timezone():
            presentation = build_fixed_start_presentation(slot, 0.142)

        self.assertEqual(presentation["window_text"], "16:00-17:30")
        self.assertEqual(presentation["average_price_text"], "£0.17/kWh")
        self.assertEqual(presentation["comparison_text"], "3.10p/kWh more")

    def test_fixed_start_comparison_can_be_cheaper_outside_search_window(self):
        slot = {
            "start": datetime(2025, 5, 25, 23, 0, tzinfo=UTC),
            "end": datetime(2025, 5, 26, 0, 0, tzinfo=UTC),
            "average_price_gbp": 0.10,
        }

        presentation = build_fixed_start_presentation(slot, 0.142)

        self.assertEqual(presentation["comparison_text"], "4.20p/kWh less")

    def test_builds_user_visible_rows_for_negative_price_appliance_window(self):
        day_start = datetime(2025, 5, 25, 0, 0, tzinfo=UTC)
        now = datetime(2025, 5, 25, 10, 17, tzinfo=UTC)
        prices = historical_agile_prices(day_start, AGILE_REGION_A_2025_05_25_PENCE)
        cheapest_slot = find_cheapest_slot(
            prices,
            now,
            duration_hours=3.5,
            start_within_hours=12,
        )
        start_timer_slot = find_cheapest_timer_slot(prices, now, 3.5, 12, "start")
        finish_timer_slot = find_cheapest_timer_slot(prices, now, 3.5, 12, "finish")

        with utc_process_timezone():
            presentation = build_find_cheapest_presentation(
                cheapest_slot,
                start_timer_slot,
                finish_timer_slot,
                duration_hours=3.5,
                now=now,
            )

        self.assertEqual(presentation["highlight_label"], "Best 3h 30m")
        self.assertEqual(presentation["best_window_text"], "12:00-15:30")
        self.assertEqual(presentation["average_price_text"], "-£0.06/kWh")
        self.assertEqual(presentation["start_timer_text"], "1h")
        self.assertEqual(
            presentation["start_timer_detail"],
            "12:17-15:47 · -£0.06/kWh · +0.01p/kWh",
        )
        self.assertEqual(presentation["finish_timer_text"], "4h")
        self.assertEqual(
            presentation["finish_timer_detail"],
            "11:47-15:17 · -£0.06/kWh · +0.18p/kWh",
        )

    def test_returns_none_without_a_cheapest_slot(self):
        now = datetime(2025, 5, 25, 10, 17, tzinfo=UTC)

        self.assertIsNone(
            build_find_cheapest_presentation(
                cheapest_slot=None,
                start_timer_slot=None,
                finish_timer_slot=None,
                duration_hours=1,
                now=now,
            )
        )

    def test_timer_and_immediate_start_agree_on_weighted_price(self):
        day_start = datetime(2025, 5, 25, 0, 0, tzinfo=UTC)
        now = day_start.replace(minute=15)
        prices = historical_agile_prices(day_start, [40, 40, 0])
        cheapest_slot = find_cheapest_slot(prices, now, 1, 1)
        timer_slot = find_cheapest_timer_slot(prices, now, 1, 1, "start")

        presentation = build_find_cheapest_presentation(
            cheapest_slot, timer_slot, None, duration_hours=1, now=now,
        )

        self.assertEqual(presentation["best_window_text"], "Now · 01:15-02:15")
        self.assertEqual(presentation["start_timer_detail"], "01:15-02:15 · £0.30/kWh")

    def test_uses_missing_timer_copy_when_cheapest_slot_exists_without_timer_data(self):
        now = datetime(2025, 5, 25, 10, 17, tzinfo=UTC)
        cheapest_slot = {
            "start": datetime(2025, 5, 25, 11, 0, tzinfo=UTC),
            "end": datetime(2025, 5, 25, 12, 0, tzinfo=UTC),
            "average_price_gbp": -0.05,
        }

        with utc_process_timezone():
            presentation = build_find_cheapest_presentation(
                cheapest_slot,
                start_timer_slot=None,
                finish_timer_slot=None,
                duration_hours=1,
                now=now,
            )

        self.assertEqual(presentation["start_timer_text"], "—")
        self.assertEqual(presentation["finish_timer_text"], "—")
        self.assertEqual(presentation["start_timer_detail"], "Not enough price data")
        self.assertEqual(presentation["finish_timer_detail"], "Not enough price data")


if __name__ == "__main__":
    unittest.main()
