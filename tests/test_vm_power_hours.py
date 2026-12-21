"""Powered-on hours: the power-state sampler, its rollup and the flags.

api/vm_power_hours.py (the Resource Graph query, sample windows across gaps,
the daily rollup, the flag rules across a daylight-saving change and the
sampler run), its storage, the /api/admin/vm-schedules shapes, freshness and
the WebJob schedule.

Synthetic data only: no real subscription ids or VM names, and no tag values
beyond the documented AutoSchedule defaults. The operational store runs on
its DuckDB development backend here.
"""

from __future__ import annotations

import base64
from contextlib import nullcontext
import dataclasses
from datetime import date, datetime, time, timedelta, timezone
import itertools
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from api import jobs
from api import vm_power_hours as vph
from api import vm_schedules as vs
from api.auth import AuthService
from api.config import Settings
from api.database import FluxDatabase
from api.main import app

UTC = timezone.utc
SUB = "00000000-0000-0000-0000-00000000c0de"
SUBSCRIPTIONS = [{"subscriptionId": SUB, "label": "Demo subscription"}]
EU = "BusinessHours-EU"
TODAY = date(2026, 9, 12)
ADMIN = "/api/admin/vm-schedules"


def principal(*roles):
    claims = [{"typ": "tid", "val": "tenant-1"}] + [{"typ": "roles", "val": role} for role in roles]
    return base64.b64encode(json.dumps({"claims": claims}).encode()).decode()


def at(day, hour=0, minute=0):
    return datetime.combine(day, time(hour, minute), tzinfo=UTC)


def resource_id(name):
    return f"/subscriptions/{SUB}/resourcegroups/rg-demo/providers/microsoft.compute/virtualmachines/{name}"


def arg_vm(name, power="PowerState/running", tags=None, *, size="Standard_D2s_v5"):
    return {
        "id": f"/subscriptions/{SUB}/resourceGroups/rg-demo/providers/Microsoft.Compute/virtualMachines/{name}",
        "name": name, "subscriptionId": SUB, "resourceGroup": "rg-demo", "location": "westeurope",
        "powerState": power, "vmSize": size, "tags": tags,
    }


def run_times(day, first_hour=-1, last_hour=26):
    """Sampler runs at minutes 7, 22, 37 and 52, from the hour before the day to two hours after it."""
    base = at(day)
    return [base + timedelta(hours=hour, minutes=minute)
            for hour in range(first_hour, last_hour) for minute in (7, 22, 37, 52)]


def samples_for(name, times, state, tag=""):
    """``state(moment)`` is the VM's power state at a run, or None when the run did not see it."""
    rows = []
    for moment in times:
        value = state(moment)
        if value is not None:
            rows.append(vph.SampleRow(moment, resource_id(name), value, tag, "Standard_D2s_v5"))
    return rows


def on_between(start, end, on="running", off="deallocated"):
    return lambda moment: on if start <= moment < end else off


def rollup(day, *sample_lists, config=None):
    samples = [row for rows in sample_lists for row in rows]
    return vph.rollup_day(day, samples, {}, config or vs.default_config(), computed_at=at(day, 23, 59))


def vm(result, name):
    return next(row for row in result.vms if row["resourceId"] == resource_id(name))


def zone_resolvers():
    """The built-in zone rules always, and the host's zone database when it has one."""
    yield "fallback", lambda: patch.object(vs, "_zone_database", return_value=None)
    if vs._zone_database("Europe/Vienna") is not None:
        yield "zoneinfo", nullcontext


class VmPowerQueryTests(unittest.TestCase):
    def test_one_query_projects_what_the_rollup_needs(self):
        query = vph.VM_POWER_QUERY
        self.assertIn("where type =~ 'microsoft.compute/virtualmachines'", query)
        projection = query.split("| project", 1)[1].split("| order by", 1)[0]
        for name in ("id", "name", "subscriptionId", "resourceGroup", "location", "powerState", "vmSize", "tags"):
            with self.subTest(name=name):
                self.assertRegex(projection, rf"\b{name}\b")
        self.assertIn("tostring(properties.extended.instanceView.powerState.code)", query)
        self.assertIn("tostring(properties.hardwareProfile.vmSize)", query)
        self.assertIn("| order by id asc", query)

    def test_fetch_sends_the_query_for_the_integration_subscriptions(self):
        provider = Mock()
        provider._access_token.return_value = "token"
        provider._query.return_value = [{"id": "row"}]
        rows = vph.fetch_vm_power_rows(provider, {"subscriptions": [{"subscriptionId": SUB}, {"label": "no id"}]})
        provider._query.assert_called_once_with(
            subscription_ids=[SUB], query=vph.VM_POWER_QUERY, access_token="token"
        )
        self.assertEqual(rows, [{"id": "row"}])

    def test_rows_normalize_ids_states_and_the_tag_name_in_any_case(self):
        samples = {
            sample.name: sample
            for sample in vph.normalize_vm_rows(
                [
                    arg_vm("VM-EU", "PowerState/running", {"AutoSchedule": " BusinessHours-EU "}),
                    arg_vm("vm-lower", "PowerState/deallocated", {"autoschedule": "BusinessHours-UK", "Owner": "demo"}),
                    arg_vm("vm-empty", "PowerState/stopped", {"AUTOSCHEDULE": "  "}),
                    arg_vm("vm-none", "", None),
                    arg_vm("VM-EU", "PowerState/deallocated", {}),
                ],
                SUBSCRIPTIONS,
            )
        }
        self.assertEqual(sorted(samples), ["VM-EU", "vm-empty", "vm-lower", "vm-none"])
        eu = samples["VM-EU"]
        self.assertEqual(
            (eu.resource_id, eu.power_state, eu.auto_schedule, eu.tag_key, eu.subscription_name, eu.vm_size),
            (resource_id("vm-eu"), "running", EU, "AutoSchedule", "Demo subscription", "Standard_D2s_v5"),
        )
        self.assertEqual((samples["vm-lower"].auto_schedule, samples["vm-lower"].tag_key),
                         ("BusinessHours-UK", "autoschedule"))
        self.assertEqual((samples["vm-empty"].auto_schedule, samples["vm-empty"].tag_key), ("", "AUTOSCHEDULE"))
        self.assertEqual((samples["vm-none"].auto_schedule, samples["vm-none"].power_state), ("", "unknown"))


class SampleWindowTests(unittest.TestCase):
    def test_on_schedule_each_run_stands_for_fifteen_minutes(self):
        times = [at(TODAY, 10, 7) + timedelta(minutes=15 * n) for n in range(4)]
        windows = vph.sample_windows(times)
        self.assertEqual(windows[1], (at(TODAY, 10, 14) + timedelta(seconds=30),
                                      at(TODAY, 10, 29) + timedelta(seconds=30)))
        # The first and last runs reach one cadence outward.
        self.assertEqual(sum((high - low for low, high in windows), timedelta()), timedelta(minutes=75))

    def test_one_missed_run_is_bridged_and_a_longer_gap_is_not(self):
        start, quarter = at(TODAY, 10, 7), timedelta(minutes=15)
        self.assertEqual(vph.sample_windows([start, start + 2 * quarter]),
                         [(start - quarter, start + quarter), (start + quarter, start + 3 * quarter)])
        first, second = vph.sample_windows([start, start + timedelta(hours=2)])
        self.assertEqual((first[1], second[0]), (start + quarter, start + timedelta(minutes=105)))


class RollupTests(unittest.TestCase):
    # Monday 14 September 2026 is summer time in Vienna: BusinessHours-EU is 05:00-17:00 UTC.
    DAY = date(2026, 9, 14)

    def test_a_vm_run_by_its_schedule_matches_it(self):
        result = rollup(self.DAY, samples_for("vm-eu", run_times(self.DAY),
                                              on_between(at(self.DAY, 5), at(self.DAY, 17)), EU))
        row = vm(result, "vm-eu")
        self.assertEqual(
            (row["sampleCount"], row["coverageHours"], row["onHours"], row["runningHours"],
             row["scheduledHours"], row["onOutsideScheduleHours"], row["scheduleKnown"]),
            (96, 24.0, 12.0, 12.0, 12.0, 0.0, True),
        )
        self.assertFalse(any(row[flag] for flag in vph.FLAGS))
        self.assertEqual(
            (result.fleet["sampleCount"], result.fleet["coverageHours"], result.fleet["maxOn"],
             result.fleet["scheduledVmHours"], result.cadence_minutes),
            (96, 24.0, 1, 12.0, 15),
        )
        self.assertEqual(result.schedule_sha256, vs.default_config().sha256)

    def test_stopped_but_allocated_counts_as_on_and_deallocated_does_not(self):
        times = run_times(self.DAY)
        result = rollup(self.DAY, samples_for("vm-stopped", times, lambda _: "stopped"),
                        samples_for("vm-deallocated", times, lambda _: "deallocated"))
        stopped, deallocated = vm(result, "vm-stopped"), vm(result, "vm-deallocated")
        self.assertEqual((stopped["onHours"], stopped["runningHours"], stopped["stoppedAllocatedHours"]),
                         (24.0, 0.0, 24.0))
        self.assertEqual((deallocated["onHours"], deallocated["coverageHours"]), (0.0, 24.0))
        self.assertEqual((result.fleet["maxOn"], result.fleet["maxRunning"], result.fleet["onVmHours"]),
                         (1, 0, 24.0))

    def test_one_missed_run_is_bridged_and_a_two_hour_gap_is_left_uncovered(self):
        times = run_times(self.DAY)
        state = on_between(at(self.DAY, 5), at(self.DAY, 17))
        one_missed = [moment for moment in times if moment != at(self.DAY, 10, 22)]
        row = vm(rollup(self.DAY, samples_for("vm-eu", one_missed, state, EU)), "vm-eu")
        self.assertEqual((row["coverageHours"], row["onHours"], row["sampleCount"]), (24.0, 12.0, 95))

        # No run from 10:00 to 12:00: covered to 10:07 and again from 11:52.
        two_hours = [moment for moment in times if not at(self.DAY, 10) <= moment < at(self.DAY, 12)]
        result = rollup(self.DAY, samples_for("vm-eu", two_hours, state, EU))
        row = vm(result, "vm-eu")
        self.assertEqual((row["coverageHours"], row["onHours"], row["scheduledHours"], row["sampleCount"]),
                         (22.25, 10.25, 10.25, 88))
        self.assertEqual(result.fleet["coverageHours"], 22.25)
        self.assertFalse(any(row[flag] for flag in vph.FLAGS))

    def test_a_vm_created_during_the_day(self):
        created, times = at(self.DAY, 12), run_times(self.DAY)
        result = rollup(
            self.DAY,
            samples_for("vm-other", times, lambda _: "deallocated"),
            samples_for("vm-new", times, lambda moment: "running" if moment >= created else None),
        )
        row = vm(result, "vm-new")
        # First seen by the 12:07 run, which stands for the time from 11:59:30.
        self.assertAlmostEqual(row["coverageHours"], 12 + 0.5 / 60)
        self.assertEqual((row["sampleCount"], row["untagged24x7"]), (48, False))

    def test_a_day_without_a_run_inside_it_has_no_rollup(self):
        just_before = [at(self.DAY) - timedelta(minutes=8)]
        self.assertIsNone(rollup(self.DAY, samples_for("vm", just_before, lambda _: "running")))
        self.assertIsNone(rollup(self.DAY))

    def test_names_come_from_the_attributes_or_the_resource_id(self):
        samples = samples_for("vm-named", run_times(self.DAY), lambda _: "running")
        named = vph.rollup_day(
            self.DAY, samples,
            {resource_id("vm-named"): {"name": "VM-Named", "subscriptionName": "Demo subscription",
                                       "location": "westeurope"}},
            vs.default_config(), computed_at=at(self.DAY, 23),
        )
        self.assertEqual(
            {key: named.vms[0][key] for key in ("name", "subscriptionId", "subscriptionName", "resourceGroup",
                                                "location", "vmSize")},
            {"name": "VM-Named", "subscriptionId": SUB, "subscriptionName": "Demo subscription",
             "resourceGroup": "rg-demo", "location": "westeurope", "vmSize": "Standard_D2s_v5"},
        )


class FlagRuleTests(unittest.TestCase):
    MONDAY = date(2026, 9, 14)  # CEST: BusinessHours-EU is 05:00-17:00 UTC.
    SATURDAY = date(2026, 9, 19)

    def test_a_tagged_vm_on_at_the_weekend_runs_outside_its_schedule(self):
        day = self.SATURDAY
        row = vm(rollup(day, samples_for("vm-eu", run_times(day), on_between(at(day, 10), at(day, 12)), EU)),
                 "vm-eu")
        self.assertEqual((row["scheduledHours"], row["onHours"], row["onOutsideScheduleHours"]), (0.0, 2.0, 2.0))
        self.assertEqual((row["runningOutsideSchedule"], row["didNotStop"]), (True, False))

    def test_a_stop_within_the_grace_is_not_flagged_and_a_vm_left_on_is(self):
        day = self.MONDAY
        times = run_times(day)
        result = rollup(
            day,
            samples_for("vm-late", times, on_between(at(day, 5), at(day, 17, 20)), EU),
            samples_for("vm-left-on", times, on_between(at(day, 5), at(day, 20)), EU),
        )
        late, left_on = vm(result, "vm-late"), vm(result, "vm-left-on")
        self.assertEqual((late["runningOutsideSchedule"], late["didNotStop"]), (False, False))
        self.assertEqual(late["onOutsideScheduleHours"], 0.0)
        self.assertEqual((left_on["runningOutsideSchedule"], left_on["didNotStop"]), (True, True))
        # On until 19:59:30, and 17:30 is the widened stop.
        self.assertAlmostEqual(left_on["onOutsideScheduleHours"], 2 + 29.5 / 60)
        self.assertEqual((result.fleet["runningOutsideSchedule"], result.fleet["didNotStop"]), (1, 1))

    def test_a_stop_without_a_sample_after_it_is_not_judged(self):
        day = self.MONDAY
        stopped_sampling = [moment for moment in run_times(day) if moment < at(day, 17, 10)]
        row = vm(rollup(day, samples_for("vm-eu", stopped_sampling, on_between(at(day, 5), at(day, 20)), EU)),
                 "vm-eu")
        self.assertEqual((row["didNotStop"], row["runningOutsideSchedule"]), (False, False))

    def test_untagged_vms_on_all_day_and_the_limits_of_that_flag(self):
        day = self.MONDAY
        times = run_times(day)
        result = rollup(
            day,
            samples_for("vm-always", times, lambda _: "running"),
            samples_for("vm-rebooted", times, lambda moment: "deallocated" if moment == at(day, 3, 7) else "running"),
            samples_for("vm-off-at-night", times, on_between(at(day, 6), at(day, 23))),
            samples_for("vm-since-morning", times, lambda moment: "running" if moment >= at(day, 6) else None),
            samples_for("vm-tagged", times, lambda _: "running", EU),
        )
        self.assertEqual(
            {row["resourceId"].rsplit("/", 1)[-1]: row["untagged24x7"] for row in result.vms},
            {"vm-always": True, "vm-rebooted": True, "vm-off-at-night": False, "vm-since-morning": False,
             "vm-tagged": False},
        )
        self.assertEqual(result.fleet["untagged24x7"], 2)
        self.assertTrue(vm(result, "vm-tagged")["runningOutsideSchedule"])

    def test_a_tag_value_without_a_schedule(self):
        day = self.MONDAY
        samples = samples_for("vm-weekend", run_times(day), lambda _: "running", "Weekend-Only")
        row = vm(rollup(day, samples), "vm-weekend")
        self.assertEqual(
            (row["scheduleKnown"], row["scheduledHours"], row["onOutsideScheduleHours"],
             row["unknownScheduleTag"], row["untagged24x7"], row["runningOutsideSchedule"]),
            (False, None, None, True, False, False),
        )
        weekend = vs.ScheduleConfig(
            (vs.Schedule("weekend-only", ("Sat", "Sun"), time(0), time(23, 59), "UTC"),), "stored"
        )
        row = vm(rollup(day, samples, config=weekend), "vm-weekend")
        self.assertEqual((row["scheduleKnown"], row["scheduledHours"], row["unknownScheduleTag"],
                          row["runningOutsideSchedule"]), (True, 0.0, False, True))

    def test_the_tag_on_the_last_sample_of_the_day_decides(self):
        day = self.MONDAY
        samples = [
            dataclasses.replace(sample, auto_schedule=EU if sample.sampled_at >= at(day, 12) else "")
            for sample in samples_for("vm-tagged-at-noon", run_times(day), on_between(at(day, 5), at(day, 17)))
        ]
        row = vm(rollup(day, samples), "vm-tagged-at-noon")
        self.assertEqual((row["autoSchedule"], row["scheduledHours"]), (EU, 12.0))


class DaylightSavingRollupTests(unittest.TestCase):
    """BusinessHours-EU is 07:00-19:00 in Vienna: 06:00-18:00 UTC before 29 March 2026, 05:00-17:00 UTC after."""

    FRIDAY, MONDAY = date(2026, 3, 27), date(2026, 3, 30)

    def test_a_vm_the_runbook_runs_is_clean_on_both_sides_of_the_change(self):
        for label, context in zone_resolvers():
            with self.subTest(resolver=label), context():
                for day, start, stop in ((self.FRIDAY, 6, 18), (self.MONDAY, 5, 17)):
                    row = vm(rollup(day, samples_for("vm-eu", run_times(day),
                                                     on_between(at(day, start), at(day, stop)), EU)), "vm-eu")
                    self.assertEqual((row["onHours"], row["scheduledHours"]), (12.0, 12.0), day)
                    self.assertFalse(any(row[flag] for flag in vph.FLAGS), day)

    def test_a_vm_still_on_winter_utc_hours_after_the_change_is_flagged(self):
        for label, context in zone_resolvers():
            with self.subTest(resolver=label), context():
                day = self.MONDAY
                row = vm(rollup(day, samples_for("vm-winter", run_times(day),
                                                 on_between(at(day, 6), at(day, 18)), EU)), "vm-winter")
                self.assertEqual((row["scheduledHours"], row["onHours"]), (12.0, 12.0))
                self.assertAlmostEqual(row["onOutsideScheduleHours"], 29.5 / 60)
                self.assertEqual((row["runningOutsideSchedule"], row["didNotStop"]), (True, True))

    def test_the_uk_schedule_after_summer_time_ends(self):
        for label, context in zone_resolvers():
            with self.subTest(resolver=label), context():
                day = date(2026, 10, 26)  # GMT: BusinessHours-UK is 08:00-18:00 UTC.
                result = rollup(
                    day,
                    samples_for("vm-uk", run_times(day), on_between(at(day, 8), at(day, 18)), "BusinessHours-UK"),
                    samples_for("vm-uk-bst", run_times(day), on_between(at(day, 7), at(day, 17)), "BusinessHours-UK"),
                )
                self.assertFalse(any(vm(result, "vm-uk")[flag] for flag in vph.FLAGS))
                # Scheduled hours are the schedule within the time sampled, on or off.
                early = vm(result, "vm-uk-bst")
                self.assertEqual((early["scheduledHours"], early["onHours"], early["runningOutsideSchedule"],
                                  early["didNotStop"]), (10.0, 10.0, True, False))
                self.assertAlmostEqual(early["onOutsideScheduleHours"], 30.5 / 60)


class DaysToRollTests(unittest.TestCase):
    def test_yesterday_is_rolled_up_again_in_its_late_window_or_when_it_has_no_rollup(self):
        yesterday = TODAY - timedelta(days=1)
        self.assertEqual(vph.days_to_roll(at(TODAY, 0, 7), True), [yesterday, TODAY])
        self.assertEqual(vph.days_to_roll(at(TODAY, 1, 22), True), [yesterday, TODAY])
        self.assertEqual(vph.days_to_roll(at(TODAY, 1, 37), True), [TODAY])
        self.assertEqual(vph.days_to_roll(at(TODAY, 9, 7), False), [yesterday, TODAY])


class SamplerTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = FluxDatabase(self.root / "flux.duckdb")
        self.store.init_operational()
        self.set_integration(True, SUBSCRIPTIONS)
        self.inventory = [
            arg_vm("vm-eu", "PowerState/running", {"AutoSchedule": EU}),
            arg_vm("vm-untagged", "PowerState/stopped"),
            arg_vm("vm-odd", "PowerState/deallocated", {"autoSchedule": "Weekend-Only"}),
        ]
        self.fetched = []

    def set_integration(self, enabled, subscriptions):
        with self.store.operational_connect() as db:
            db.execute(
                "UPDATE azure_integration SET enabled = ?, auth_mode = 'managed_identity', "
                "subscriptions_json = ? WHERE id = 'azure'",
                [enabled, json.dumps(subscriptions)],
            )

    def fetch(self, integration):
        self.fetched.append(integration)
        return list(self.inventory)

    def sample(self, moment, fetch=None):
        """One run at ``moment``, with the operational clock at the same time."""
        ticks = (moment + timedelta(milliseconds=step) for step in itertools.count())
        with patch("api.database.utc_now", side_effect=lambda: next(ticks)):
            return vph.run_sampler(self.store, fetch or self.fetch, now=lambda: moment)

    def ledger(self):
        with self.store.operational_connect(read_only=True) as db:
            return db.execute(
                "SELECT status, row_count, retained_last_good, message FROM sync_source_runs "
                "WHERE source = ? ORDER BY started_at",
                [vph.SOURCE],
            ).fetchall()


class SamplerRunTests(SamplerTestCase):
    MONDAY = date(2026, 9, 14)

    def test_runs_store_samples_names_and_the_days_rollup(self):
        day = self.MONDAY
        for minute in (7, 22, 37):
            self.assertEqual(self.sample(at(day, 9, minute)), 0)

        self.assertEqual(len(self.fetched), 3)
        self.assertEqual([item["subscriptionId"] for item in self.fetched[0]["subscriptions"]], [SUB])
        samples = self.store.vm_power_samples_between(at(day), at(day + timedelta(days=1)))
        self.assertEqual(len(samples), 9)
        self.assertEqual({sample.sampled_at for sample in samples}, {at(day, 9, minute) for minute in (7, 22, 37)})
        self.assertEqual(self.store.vm_power_vm_attributes()[resource_id("vm-eu")]["subscriptionName"],
                         "Demo subscription")
        [fleet] = self.store.vm_power_fleet_rows(day, day)
        self.assertEqual(
            (fleet["sampleCount"], fleet["coverageHours"], fleet["vmCount"], fleet["maxOn"], fleet["maxRunning"],
             fleet["cadenceMinutes"]),
            (3, 1.0, 3, 2, 1, 15),
        )
        days = {row["resourceId"].rsplit("/", 1)[-1]: row for row in self.store.vm_power_day_rows(day, day)}
        self.assertEqual((days["vm-eu"]["onHours"], days["vm-eu"]["scheduledHours"]), (1.0, 1.0))
        self.assertEqual((days["vm-untagged"]["stoppedAllocatedHours"], days["vm-odd"]["unknownScheduleTag"]),
                         (1.0, True))
        status, rows, retained, message = self.ledger()[-1]
        self.assertEqual((status, rows, retained), ("succeeded", 3, False))
        for text in (
            "Sampled 3 VMs at 2026-09-14 09:37 UTC", "running 1, stopped (allocated) 1, deallocated 1",
            "BusinessHours-EU 1", "untagged 1", "no known schedule 1 (Weekend-Only 1)",
            "tag names as returned: AutoSchedule 1, autoSchedule 1", "Rolled up 2026-09-14",
        ):
            self.assertIn(text, message)

    def test_after_midnight_yesterday_is_rolled_up_again(self):
        sunday = self.MONDAY - timedelta(days=1)
        self.sample(at(sunday, 23, 37))
        self.sample(at(sunday, 23, 52))
        [before] = self.store.vm_power_fleet_rows(sunday, sunday)
        self.sample(at(self.MONDAY, 0, 7))
        [after] = self.store.vm_power_fleet_rows(sunday, sunday)
        self.assertEqual(datetime.fromisoformat(before["computedAt"]), at(sunday, 23, 52))
        self.assertEqual(datetime.fromisoformat(after["computedAt"]), at(self.MONDAY, 0, 7))
        self.assertEqual((before["sampleCount"], after["sampleCount"]), (2, 2))
        self.assertEqual(len(self.store.vm_power_fleet_rows(self.MONDAY, self.MONDAY)), 1)

    def test_skips_store_nothing_and_warn(self):
        self.set_integration(False, SUBSCRIPTIONS)
        self.assertEqual(self.sample(at(TODAY, 9, 7)), vph.EXIT_WARNING)
        self.set_integration(True, [])
        self.assertEqual(self.sample(at(TODAY, 9, 22)), vph.EXIT_WARNING)
        self.set_integration(True, SUBSCRIPTIONS)
        self.assertEqual(self.sample(at(TODAY, 9, 37), fetch=lambda _: []), vph.EXIT_WARNING)

        self.assertIsNone(self.store.vm_power_latest_sample_at())
        self.assertEqual(self.fetched, [])
        ledger = self.ledger()
        self.assertEqual([(row[0], row[2]) for row in ledger], [("skipped", True)] * 3)
        for row, text in zip(ledger, ("is disabled", "has no subscriptions", "returned no virtual machines")):
            self.assertIn(text, row[3])

    def test_a_resource_graph_failure_stores_nothing_and_exits_1(self):
        def throttled(_integration):
            raise RuntimeError("Azure Resource Graph returned HTTP 429: throttled")

        self.assertEqual(self.sample(at(TODAY, 9, 7), fetch=throttled), 1)
        [(status, rows, retained, message)] = self.ledger()
        self.assertEqual((status, rows, retained), ("failed", 0, True))
        self.assertIn("HTTP 429", message)
        self.assertIsNone(self.store.vm_power_latest_sample_at())

    def test_a_rollup_failure_keeps_the_samples_and_warns(self):
        with patch.object(self.store, "replace_vm_power_day", side_effect=RuntimeError("rollup write failed")):
            self.assertEqual(self.sample(at(TODAY, 9, 7)), vph.EXIT_WARNING)
        [(status, rows, _retained, message)] = self.ledger()
        self.assertEqual((status, rows), ("partial", 3))
        self.assertIn("rollup write failed", message)
        self.assertEqual(self.store.vm_power_latest_sample_at(), at(TODAY, 9, 7))

    def test_samples_and_run_records_older_than_35_days_are_pruned_and_rollups_kept(self):
        old = at(TODAY, 9, 7) - timedelta(days=36)
        self.sample(old)
        self.sample(at(TODAY, 9, 7))
        self.assertEqual(self.store.vm_power_samples_between(old - timedelta(hours=1), old + timedelta(hours=1)), [])
        [(status, _rows, _retained, message)] = self.ledger()
        self.assertEqual(status, "succeeded")
        self.assertIn("Pruned 3 samples older than 35 days.", message)
        self.assertEqual(len(self.store.vm_power_fleet_rows(old.date(), old.date())), 1)

    def test_the_webjob_entry_holds_the_lease_and_never_touches_duckdb(self):
        settings = dataclasses.replace(jobs.settings, database_path=self.root / "flux.duckdb")
        with patch.object(jobs, "settings", settings), \
                patch.object(jobs, "publish_analytics_snapshot", side_effect=AssertionError("published a snapshot")), \
                patch.object(self.store, "writer_lease", side_effect=AssertionError("took the writer lease")), \
                patch.object(self.store, "connect", side_effect=AssertionError("opened the analytical database")), \
                patch.object(self.store, "init_operational", side_effect=AssertionError("replayed the schema")), \
                patch("api.vm_power_hours._utc_now", return_value=at(TODAY, 9, 7)):
            self.assertEqual(jobs.vm_power_sampler_sync(self.store, fetch=self.fetch), 0)
            with self.store.singleton_lease(vph.LEASE):
                self.assertEqual(jobs.vm_power_sampler_sync(self.store, fetch=self.fetch), 0)
        self.assertEqual(len(self.fetched), 1)
        self.assertEqual(jobs.EXIT_PARTIAL, vph.EXIT_WARNING)

    def test_the_webjob_replays_the_schema_only_when_its_tables_are_missing(self):
        fresh = FluxDatabase(self.root / "fresh.duckdb")
        self.assertFalse(fresh.vm_power_tables_ready())
        settings = dataclasses.replace(jobs.settings, database_path=self.root / "fresh.duckdb")
        with patch.object(jobs, "settings", settings):
            # A new store's integration has no subscriptions yet: created, then skipped.
            self.assertEqual(jobs.vm_power_sampler_sync(fresh, fetch=self.fetch), vph.EXIT_WARNING)
        self.assertTrue(fresh.vm_power_tables_ready())
        self.assertEqual(self.fetched, [])


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = FluxDatabase(Path(self.temp.name) / "flux.duckdb")
        self.store.init_operational()
        self.client = TestClient(app, raise_server_exceptions=False)
        original_auth = app.state.auth
        self.addCleanup(setattr, app.state, "auth", original_auth)
        app.state.auth = AuthService(Settings(auth_mode="mock", allow_mock_auth=True))
        patcher = patch("api.main.database", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)

    def get(self, path, **params):
        response = self.client.get(path, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def use_entra(self):
        app.state.auth = AuthService(Settings(
            auth_mode="entra", trust_easyauth_headers=True, entra_tenant_id="tenant-1",
            entra_admin_assignments=("flux.admin",), entra_reader_assignments=("flux.reader",),
        ))
        return {"x-ms-client-principal": principal("flux.reader")}


class ScheduleAdminApiTests(ApiTestCase):
    WEEKEND = {"days": ["Sat", "Sun"], "start": "09:00", "stop": "17:00", "timeZone": "Europe/London",
               "note": "synthetic"}

    def tags(self, body):
        return [item["tagValue"] for item in body["items"]]

    def test_read_add_replace_remove_replace_all_and_reset(self):
        body = self.get(ADMIN)
        self.assertEqual((body["source"], self.tags(body), len(body["defaults"]), body["weekdays"][0]),
                         ("default", ["BusinessHours-EU", "BusinessHours-UK"], 2, "Mon"))

        added = self.client.put(f"{ADMIN}/Lab-Weekend", json=self.WEEKEND)
        self.assertEqual(added.status_code, 201, added.text)
        body = added.json()
        self.assertEqual((body["created"], body["source"], self.tags(body)),
                         (True, "stored", ["BusinessHours-EU", "BusinessHours-UK", "Lab-Weekend"]))
        self.assertTrue(body["updatedBy"] and body["updatedAt"])

        replaced = self.client.put(f"{ADMIN}/lab-weekend", json=self.WEEKEND | {"stop": "18:00"})
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertEqual((replaced.json()["created"], self.tags(replaced.json())[-1],
                          replaced.json()["items"][-1]["stop"]), (False, "lab-weekend", "18:00"))

        removed = self.client.delete(f"{ADMIN}/LAB-WEEKEND")
        self.assertEqual((removed.status_code, removed.json()["deleted"], len(removed.json()["items"])), (200, True, 2))
        self.assertEqual(self.client.delete(f"{ADMIN}/LAB-WEEKEND").status_code, 404)

        emptied = self.client.put(ADMIN, json={"schedules": []})
        self.assertEqual((emptied.status_code, emptied.json()["items"], emptied.json()["source"]), (200, [], "stored"))

        reset = self.client.post(f"{ADMIN}/reset")
        self.assertEqual((reset.status_code, reset.json()["source"], len(reset.json()["items"])), (200, "default", 2))

    def test_validation_errors_answer_422_with_the_reason(self):
        same = self.client.put(ADMIN, json={"schedules": [
            {"tagValue": "Lab", "days": ["Mon"], "start": "07:00", "stop": "07:00", "timeZone": "UTC"}]})
        self.assertEqual(same.status_code, 422)
        self.assertIn("differ", same.json()["detail"])
        self.assertEqual(self.client.put(ADMIN, json={"items": []}).status_code, 422)
        self.assertEqual(self.client.put(ADMIN, json=[]).status_code, 422)
        zone = self.client.put(f"{ADMIN}/Lab", json=self.WEEKEND | {"timeZone": "Mars/Olympus_Mons"})
        self.assertEqual(zone.status_code, 422)
        self.assertIn("Unknown time zone", zone.json()["detail"])
        self.assertEqual(self.store.vm_power_schedule_config().source, "default")

    def test_only_admins_edit_the_mapping(self):
        reader = self.use_entra()
        self.assertEqual(self.client.get(ADMIN, headers=reader).status_code, 403)
        self.assertEqual(self.client.put(f"{ADMIN}/Lab", json=self.WEEKEND, headers=reader).status_code, 403)
        self.assertEqual(self.client.post(f"{ADMIN}/reset", headers=reader).status_code, 403)
        self.assertEqual(self.client.get(ADMIN).status_code, 401)


class SamplerOperationsTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = FluxDatabase(Path(self.temp.name) / "flux.duckdb")
        self.store.init()

    def entry(self):
        return next(item for item in self.store.source_freshness() if item["source"] == vph.SOURCE)

    def test_the_sampler_is_listed_before_its_first_run_and_follows_its_newest_sample(self):
        item = self.entry()
        self.assertEqual(
            (item["label"], item["schedule"], item["staleAfterHours"], item["observedAt"], item["health"]),
            ("VM power-state sampler", "Every 15 minutes at :07, :22, :37 and :52", 2, None, "healthy"),
        )
        self.assertIn(datetime.fromisoformat(item["nextExpectedAt"]).minute, (7, 22, 37, 52))

        moment = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)
        self.store.record_vm_power_samples(
            moment, vph.normalize_vm_rows([arg_vm("vm-1"), arg_vm("vm-2", "PowerState/deallocated")], SUBSCRIPTIONS)
        )
        item = self.entry()
        self.assertEqual((item["rowCount"], item["stale"], item["health"]), (2, False, "healthy"))
        self.assertEqual(datetime.fromisoformat(item["observedAt"]), moment)
        with patch("api.database.utc_now", return_value=moment + timedelta(hours=3)):
            self.assertEqual((self.entry()["stale"], self.entry()["health"]), (True, "stale"))

    def test_the_webjob_runs_every_15_minutes_from_minute_7(self):
        root = Path(__file__).resolve().parents[1] / "App_Data" / "jobs" / "triggered" / "flux-vm-power-sampler"
        settings = json.loads((root / "settings.job").read_text())
        self.assertEqual(settings, {"schedule": "0 7/15 * * * *", "is_singleton": True})
        offset, step = settings["schedule"].split()[1].split("/")
        self.assertEqual((int(offset), int(step)),
                         (vph.CRON_MINUTE_OFFSET, int(vph.CADENCE.total_seconds() // 60)))
        self.assertIn("vm_power_sampler_sync", (root / "run.py").read_text())


if __name__ == "__main__":
    unittest.main()
