"""AutoSchedule schedules: time zones, daylight saving and the tag mapping.

api/vm_schedules.py: zone resolution with and without a time zone database,
UTC intervals across the EU and UK clock changes, the skipped and repeated
hours, a schedule that crosses UTC midnight, parsing, and the stored mapping.

Synthetic data only. The operational store runs on its DuckDB development
backend here. Tests that need the host's zone database skip without one
(Windows without the tzdata package); the built-in fallback runs everywhere.
"""

from __future__ import annotations

from contextlib import nullcontext
import dataclasses
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from api import vm_schedules as vs
from api.database import FluxDatabase

UTC = timezone.utc
HAS_ZONE_DATABASE = vs._zone_database("Europe/Vienna") is not None


def utc(*parts):
    return datetime(*parts, tzinfo=UTC)


def day_bounds(day):
    start = datetime.combine(day, time(0), tzinfo=UTC)
    return start, start + timedelta(days=1)


def without_zone_database():
    return patch.object(vs, "_zone_database", return_value=None)


def resolvers():
    """The built-in fallback always, and the host's zone database when it has one."""
    yield "fallback", without_zone_database
    if HAS_ZONE_DATABASE:
        yield "zoneinfo", nullcontext


class ZoneResolutionTests(unittest.TestCase):
    def test_the_fallback_follows_the_eu_rule_in_vienna_and_london(self):
        with without_zone_database():
            vienna = vs.resolve_zone("Europe/Vienna")
            london = vs.resolve_zone(" Europe/London ")
        self.assertIsInstance(vienna, vs.EuRuleZone)
        for zone, moment, hours in (
            (vienna, utc(2026, 1, 15, 12), 1),
            (vienna, utc(2026, 7, 15, 12), 2),
            (vienna, utc(2026, 3, 29, 0, 59, 59), 1),
            (vienna, utc(2026, 3, 29, 1), 2),
            (vienna, utc(2026, 10, 25, 0, 59, 59), 2),
            (vienna, utc(2026, 10, 25, 1), 1),
            (london, utc(2026, 3, 29, 0, 59), 0),
            (london, utc(2026, 3, 29, 1), 1),
            (london, utc(2026, 10, 25, 1), 0),
        ):
            with self.subTest(zone=zone.key, moment=moment):
                self.assertEqual(moment.astimezone(zone).utcoffset(), timedelta(hours=hours))

    def test_skipped_and_repeated_wall_times_follow_pep_495(self):
        for label, context in resolvers():
            with self.subTest(resolver=label), context():
                london = vs.resolve_zone("Europe/London")
                # 01:30 does not exist on 29 March 2026: fold=0 reads it before the change.
                self.assertEqual(datetime(2026, 3, 29, 1, 30, tzinfo=london).astimezone(UTC),
                                 utc(2026, 3, 29, 1, 30))
                self.assertEqual(datetime(2026, 3, 29, 1, 30, fold=1, tzinfo=london).astimezone(UTC),
                                 utc(2026, 3, 29, 0, 30))
                # 01:30 occurs twice on 25 October 2026: fold=0 is the first, in summer time.
                self.assertEqual(datetime(2026, 10, 25, 1, 30, tzinfo=london).astimezone(UTC),
                                 utc(2026, 10, 25, 0, 30))
                self.assertEqual(datetime(2026, 10, 25, 1, 30, fold=1, tzinfo=london).astimezone(UTC),
                                 utc(2026, 10, 25, 1, 30))
                second = utc(2026, 10, 25, 1, 30).astimezone(london)
                self.assertEqual((second.hour, second.minute, second.fold), (1, 30, 1))

    def test_fixed_offsets_utc_and_unknown_names_without_a_zone_database(self):
        with without_zone_database():
            self.assertEqual(vs.resolve_zone("Etc/GMT+8").utcoffset(None), timedelta(hours=-8))
            self.assertEqual(vs.resolve_zone("Etc/GMT-14").utcoffset(None), timedelta(hours=14))
            self.assertIs(vs.resolve_zone("UTC"), UTC)
            for name in ("Etc/GMT+13", "Mars/Olympus_Mons", "", None, "America/Los_Angeles"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    vs.resolve_zone(name)

    def test_unknown_names_fail_on_any_host(self):
        for name in ("Mars/Olympus_Mons", "../etc/passwd", "Europe"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Unknown time zone"):
                vs.resolve_zone(name)


@unittest.skipUnless(HAS_ZONE_DATABASE, "no time zone database on this host")
class FallbackParityTests(unittest.TestCase):
    """Every built-in European zone agrees with the host's zone database, 2021 to 2030."""

    def test_offsets_folds_and_wall_times_match_zoneinfo(self):
        from zoneinfo import ZoneInfo

        for key, standard in sorted(vs._EU_RULE_ZONES.items()):
            reference, fallback = ZoneInfo(key), vs.EuRuleZone(key, standard)
            with self.subTest(zone=key):
                for year in range(2021, 2031):
                    instants = [utc(year, month, 1, 12) for month in range(1, 13)]
                    for sunday in (vs._last_sunday(year, 3), vs._last_sunday(year, 10)):
                        base = datetime.combine(sunday, time(0), tzinfo=UTC) - timedelta(days=3)
                        instants += [base + timedelta(minutes=30 * step) for step in range(7 * 48)]
                        for step in range(-8, 12):
                            wall = datetime.combine(sunday, time(0)) + timedelta(minutes=30 * step)
                            for fold in (0, 1):
                                self.assertEqual(
                                    wall.replace(fold=fold, tzinfo=fallback).astimezone(UTC),
                                    wall.replace(fold=fold, tzinfo=reference).astimezone(UTC),
                                    (wall, fold),
                                )
                    for moment in instants:
                        ours, theirs = moment.astimezone(fallback), moment.astimezone(reference)
                        self.assertEqual(
                            (ours.replace(tzinfo=None), ours.fold, ours.utcoffset()),
                            (theirs.replace(tzinfo=None), theirs.fold, theirs.utcoffset()),
                            moment,
                        )


class ScheduleIntervalTests(unittest.TestCase):
    EU, UK = vs.DEFAULT_SCHEDULES

    def intervals(self, schedule, day):
        return vs.schedule_intervals(schedule, *day_bounds(day))

    def test_the_eu_schedule_is_an_hour_earlier_in_utc_once_summer_time_starts(self):
        for label, context in resolvers():
            with self.subTest(resolver=label), context():
                # Friday 27 March 2026 is CET, Monday 30 March CEST.
                self.assertEqual(self.intervals(self.EU, date(2026, 3, 27)),
                                 [(utc(2026, 3, 27, 6), utc(2026, 3, 27, 18))])
                self.assertEqual(self.intervals(self.EU, date(2026, 3, 28)), [])
                self.assertEqual(self.intervals(self.EU, date(2026, 3, 29)), [])
                self.assertEqual(self.intervals(self.EU, date(2026, 3, 30)),
                                 [(utc(2026, 3, 30, 5), utc(2026, 3, 30, 17))])

    def test_the_uk_schedule_is_an_hour_later_in_utc_once_summer_time_ends(self):
        for label, context in resolvers():
            with self.subTest(resolver=label), context():
                # Friday 23 October 2026 is BST, Monday 26 October GMT.
                self.assertEqual(self.intervals(self.UK, date(2026, 10, 23)),
                                 [(utc(2026, 10, 23, 7), utc(2026, 10, 23, 17))])
                self.assertEqual(self.intervals(self.UK, date(2026, 10, 25)), [])
                self.assertEqual(self.intervals(self.UK, date(2026, 10, 26)),
                                 [(utc(2026, 10, 26, 8), utc(2026, 10, 26, 18))])

    def test_a_start_in_the_skipped_hour_and_one_in_the_repeated_hour(self):
        sunday = vs.Schedule("Sunday-Night", ("Sun",), time(1, 30), time(3, 30), "Europe/London")
        for label, context in resolvers():
            with self.subTest(resolver=label), context():
                # Spring: 01:30 is read before the change (01:30 UTC), and 03:30 BST is 02:30 UTC.
                self.assertEqual(self.intervals(sunday, date(2026, 3, 29)),
                                 [(utc(2026, 3, 29, 1, 30), utc(2026, 3, 29, 2, 30))])
                # Autumn: from the first 01:30 (00:30 UTC) to 03:30 GMT, three hours.
                self.assertEqual(self.intervals(sunday, date(2026, 10, 25)),
                                 [(utc(2026, 10, 25, 0, 30), utc(2026, 10, 25, 3, 30))])

    def test_a_schedule_behind_utc_crosses_utc_midnight(self):
        pacific = vs.Schedule("Pacific", vs.WEEKDAYS[:5], time(7), time(19), "Etc/GMT+8")
        for label, context in resolvers():
            with self.subTest(resolver=label), context():
                # Monday 14 September 2026, 07:00-19:00 local is 15:00 to 03:00 UTC.
                self.assertEqual(self.intervals(pacific, date(2026, 9, 14)),
                                 [(utc(2026, 9, 14, 15), utc(2026, 9, 15))])
                self.assertEqual(self.intervals(pacific, date(2026, 9, 15)),
                                 [(utc(2026, 9, 15), utc(2026, 9, 15, 3)),
                                  (utc(2026, 9, 15, 15), utc(2026, 9, 16))])
                # Friday evening falls on Saturday in UTC.
                self.assertEqual(self.intervals(pacific, date(2026, 9, 19)),
                                 [(utc(2026, 9, 19), utc(2026, 9, 19, 3))])

    def test_an_overnight_schedule_runs_into_the_next_local_day(self):
        night = vs.Schedule("Night", ("Mon",), time(22), time(6), "Europe/Vienna")
        for label, context in resolvers():
            with self.subTest(resolver=label), context():
                # CEST: Monday 22:00 is 20:00 UTC and Tuesday 06:00 is 04:00 UTC.
                self.assertEqual(self.intervals(night, date(2026, 9, 14)),
                                 [(utc(2026, 9, 14, 20), utc(2026, 9, 15))])
                self.assertEqual(self.intervals(night, date(2026, 9, 15)),
                                 [(utc(2026, 9, 15), utc(2026, 9, 15, 4))])

    def test_interval_helpers(self):
        base, hour = utc(2026, 9, 14, 8), timedelta(hours=1)
        merged = vs.merge_intervals([(base + 2 * hour, base + 3 * hour), (base, base + hour),
                                     (base + hour, base + 2 * hour), (base + 5 * hour, base + 5 * hour)])
        self.assertEqual(merged, [(base, base + 3 * hour)])
        self.assertEqual(vs.overlap_seconds(base - hour / 2, base + hour / 2, merged), 1800)
        self.assertEqual(vs.widen([(base, base + hour), (base + 1.5 * hour, base + 2 * hour)], hour / 2),
                         [(base - hour / 2, base + 2.5 * hour)])


class ScheduleParsingTests(unittest.TestCase):
    BASE = {"tagValue": "Lab", "days": ["Mon"], "start": "07:00", "stop": "19:00",
            "timeZone": "Europe/Vienna"}

    def test_the_defaults_are_the_documented_production_schedules(self):
        weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri"]
        self.assertEqual(
            [item.as_json() | {"note": ""} for item in vs.DEFAULT_SCHEDULES],
            [
                {"tagValue": "BusinessHours-EU", "days": weekdays, "start": "07:00", "stop": "19:00",
                 "timeZone": "Europe/Vienna", "note": ""},
                {"tagValue": "BusinessHours-UK", "days": weekdays, "start": "08:00", "stop": "18:00",
                 "timeZone": "Europe/London", "note": ""},
            ],
        )
        config = vs.default_config()
        self.assertEqual(config.source, "default")
        self.assertIs(config.lookup(" businesshours-eu "), vs.DEFAULT_SCHEDULES[0])
        self.assertIsNone(config.lookup(""))
        self.assertIsNone(config.lookup("BusinessHours-US"))

    def test_a_schedule_parses_and_normalizes(self):
        with without_zone_database():
            schedule = vs.parse_schedule(self.BASE | {
                "tagValue": " Lab ", "days": ["sat", "Mon", "MON"], "start": "06:30", "stop": "23:59",
                "note": "synthetic",
            })
        self.assertEqual(schedule, vs.Schedule("Lab", ("Mon", "Sat"), time(6, 30), time(23, 59),
                                               "Europe/Vienna", "synthetic"))
        self.assertEqual(vs.parse_schedule(self.BASE, tag_value="From-Path").tag_value, "From-Path")

    def test_an_invalid_schedule_says_why(self):
        for change, message in (
            ({"tagValue": "  "}, "tagValue"),
            ({"tagValue": "a\nb"}, "one line"),
            ({"days": []}, "days"),
            ({"days": "Mon"}, "days"),
            ({"days": ["Funday"]}, "not a day"),
            ({"start": "7:00"}, "start"),
            ({"stop": "24:00"}, "stop"),
            ({"stop": "07:00"}, "differ"),
            ({"timeZone": "Mars/Olympus_Mons"}, "Unknown time zone"),
            ({"note": "x" * 501}, "note"),
        ):
            with self.subTest(change=change), without_zone_database(), \
                    self.assertRaisesRegex(ValueError, message):
                vs.parse_schedule(self.BASE | change)
        with self.assertRaisesRegex(ValueError, "JSON object"):
            vs.parse_schedule(["Mon"])

    def test_a_mapping_refuses_a_tag_value_twice_ignoring_case(self):
        with without_zone_database(), self.assertRaisesRegex(ValueError, r"schedules\[1\]: .*listed twice"):
            vs.parse_schedules([self.BASE, self.BASE | {"tagValue": "LAB "}])
        with self.assertRaisesRegex(ValueError, "must be a list"):
            vs.parse_schedules(self.BASE)
        with self.assertRaisesRegex(ValueError, r"schedules\[0\]: start"):
            vs.parse_schedules([self.BASE | {"start": "noon"}])

    def test_the_hash_ignores_notes_and_order_but_not_the_rules(self):
        eu, uk = vs.DEFAULT_SCHEDULES
        self.assertEqual(vs.schedules_sha256([eu, uk]),
                         vs.schedules_sha256([uk, dataclasses.replace(eu, note="changed")]))
        self.assertNotEqual(vs.schedules_sha256([eu, uk]),
                            vs.schedules_sha256([eu, dataclasses.replace(uk, stop=time(19))]))
        self.assertRegex(vs.default_config().sha256, "^[0-9A-F]{64}$")

    def test_adding_replacing_and_removing_one_tag_value(self):
        eu, uk = vs.DEFAULT_SCHEDULES
        later = dataclasses.replace(eu, tag_value="businesshours-eu", stop=time(20))
        self.assertEqual(vs.with_schedule([eu, uk], later), (later, uk))
        self.assertEqual(vs.without_schedule([eu, uk], " BUSINESSHOURS-UK"), (eu,))


class ScheduleStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = FluxDatabase(Path(self.temp.name) / "flux.duckdb")
        self.store.init_operational()

    def test_the_defaults_apply_until_a_mapping_is_stored_and_after_a_reset(self):
        config = self.store.vm_power_schedule_config()
        self.assertEqual((config.source, config.schedules), ("default", vs.DEFAULT_SCHEDULES))

        lab = vs.Schedule("Lab", ("Sat",), time(9), time(12), "Europe/Vienna", "synthetic")
        stored = self.store.replace_vm_power_schedules([lab, vs.DEFAULT_SCHEDULES[1]], actor="Schedule Editor")
        self.assertEqual(
            (stored.source, stored.updated_by, [item.tag_value for item in stored.schedules]),
            ("stored", "Schedule Editor", ["BusinessHours-UK", "Lab"]),
        )
        self.assertEqual(stored.schedules[1], lab)
        self.assertEqual(stored.updated_at.utcoffset(), timedelta(0))
        self.assertEqual(self.store.vm_power_schedule_config().sha256, stored.sha256)

        empty = self.store.replace_vm_power_schedules([], actor="Schedule Editor")
        self.assertEqual((empty.source, empty.schedules), ("stored", ()))
        self.assertEqual(self.store.reset_vm_power_schedules().source, "default")
        self.assertEqual(self.store.vm_power_schedule_config().schedules, vs.DEFAULT_SCHEDULES)


if __name__ == "__main__":
    unittest.main()
