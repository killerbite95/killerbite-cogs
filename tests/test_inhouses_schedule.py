"""Deterministic tests for weekly queue windows."""

import importlib.util
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SPEC = importlib.util.spec_from_file_location("inhouses_queue_schedule", Path(__file__).resolve().parents[1] / "inhouses_lol" / "queue_schedule.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def stamp(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()


class ScheduleTests(unittest.TestCase):
    def test_opening_and_closing_boundaries(self):
        schedule = {"weekdays": 1, "start_minute": 540, "end_minute": 1020, "timezone": "UTC"}
        self.assertFalse(MODULE.schedule_open(schedule, stamp(2026, 1, 5, 8, 59)))
        self.assertTrue(MODULE.schedule_open(schedule, stamp(2026, 1, 5, 9)))
        self.assertTrue(MODULE.schedule_open(schedule, stamp(2026, 1, 5, 16, 59)))
        self.assertFalse(MODULE.schedule_open(schedule, stamp(2026, 1, 5, 17)))
        self.assertFalse(MODULE.schedule_open(schedule, stamp(2026, 1, 6, 10)))

    def test_cross_midnight_is_assigned_to_start_day(self):
        schedule = {"weekdays": 1, "start_minute": 1320, "end_minute": 120, "timezone": "UTC"}
        self.assertTrue(MODULE.schedule_open(schedule, stamp(2026, 1, 5, 23)))
        self.assertTrue(MODULE.schedule_open(schedule, stamp(2026, 1, 6, 1)))
        self.assertFalse(MODULE.schedule_open(schedule, stamp(2026, 1, 6, 2)))
        self.assertFalse(MODULE.schedule_open(schedule, stamp(2026, 1, 6, 23)))

    def test_invalid_configuration_and_unavailable_zone_fail_closed(self):
        for value in ((0, 0, 1, 'UTC'), (1, 1, 1, 'UTC'), (1, 0, 1, 'Not/A_Timezone')):
            with self.assertRaises(ValueError):
                MODULE.validate_schedule(*value)
        self.assertFalse(MODULE.schedule_open({"weekdays": 127, "start_minute": 0, "end_minute": 1, "timezone": "Not/A_Timezone"}, 0))
        self.assertTrue(MODULE.schedule_open(None, 0))

    def test_daylight_saving_gap_when_zone_is_available(self):
        try:
            ZoneInfo('Europe/Madrid')
        except ZoneInfoNotFoundError:
            self.skipTest('IANA time-zone data is unavailable locally')
        schedule = {"weekdays": 64, "start_minute": 120, "end_minute": 180, "timezone": "Europe/Madrid"}
        self.assertFalse(MODULE.schedule_open(schedule, stamp(2026, 3, 29, 0, 30)))
        self.assertFalse(MODULE.schedule_open(schedule, stamp(2026, 3, 29, 1, 30)))
