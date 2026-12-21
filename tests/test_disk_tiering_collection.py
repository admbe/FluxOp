"""Disk tiering collection: synthetic getBatch metrics -> hourly rollups -> P95.

Fake transports return the documented metrics:getBatch and Resource Graph
response shapes; every resource, value and price is synthetic.
"""

import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlparse

from api import disk_tiering_store as store
from api.database import FluxDatabase
from api.disk_tiering import ASR_REPLICA, ATTACHED, KEEP_PREMIUM, NO_METRICS, RESERVED, STRONG_CANDIDATE, UNATTACHED
from api.disk_tiering_collector import (
    BYTES_PER_MIB,
    DATA_DISK_METRICS,
    DISK_METRICS,
    CollectionConfig,
    MetricBatch,
    MetricsBatchClient,
    ResourceGraphClient,
    fetch_inventory,
    lun_targets,
    parse_disk_batch,
    parse_lun_batch,
    parse_time,
    plan_rounds,
    rollup_hourly,
    target_windows,
)
from api.disk_tiering_job import run_disk_tiering
from api.telemetry import TelemetryError, _percentile

UTC = timezone.utc
SUB = "00000000-0000-4000-8000-000000000001"


def disk_id(name):
    return f"/subscriptions/{SUB}/resourcegroups/rg-synthetic/providers/microsoft.compute/disks/{name}"


def vm_id(name):
    return f"/subscriptions/{SUB}/resourcegroups/rg-synthetic/providers/microsoft.compute/virtualmachines/{name}"


class Credential:
    def __init__(self):
        self.scopes = []

    def get_token(self, scope):
        self.scopes.append(scope)
        return type("Token", (), {"token": "synthetic-token", "expires_on": time.time() + 3600})()


def five_minute_points(start, hours, value):
    points = []
    for hour in range(hours):
        for step in range(12):
            observed = start + timedelta(hours=hour, minutes=5 * step)
            points.append((observed, value(hour, step)))
    return points


def series(points, lun=None):
    return {
        "metadatavalues": [] if lun is None else [{"name": {"value": "lun", "localizedValue": "LUN"}, "value": lun}],
        "data": [
            {"timeStamp": observed.strftime("%Y-%m-%dT%H:%M:%SZ"), "average": value}
            for observed, value in points
        ],
    }


def metric(name, timeseries):
    return {"name": {"value": name, "localizedValue": name}, "unit": "CountPerSecond",
            "timeseries": timeseries, "errorCode": "Success"}


class RollupTests(unittest.TestCase):
    def test_hourly_rollup_is_mean_peak_and_count(self):
        start = datetime(2026, 9, 1, 10, tzinfo=UTC)
        points = five_minute_points(start, 2, lambda hour, step: hour * 10 + step)
        points.append((start + timedelta(minutes=7), None))
        hours = rollup_hourly(points)
        self.assertEqual(hours[start], (5.5, 11.0, 12))
        self.assertEqual(hours[start + timedelta(hours=1)], (15.5, 21.0, 12))

    def test_distinct_maximum_drives_the_hourly_peak(self):
        # VM latency reports a maximum above its 5-minute average; the spike
        # percentiles read it, as the workbook's did.
        start = datetime(2026, 9, 1, 10, tzinfo=UTC)
        points = [(start + timedelta(minutes=5 * step), 2.0, 9.0 if step == 3 else 2.5) for step in range(12)]
        self.assertEqual(rollup_hourly(points)[start], (2.0, 9.0, 12))
        vm, target = vm_id("spiky-vm"), disk_id("spiky-data")
        payload = {"values": [{"resourceid": vm, "value": [metric("Data Disk Latency", [{
            "metadatavalues": [{"name": {"value": "lun"}, "value": "0"}],
            "data": [
                {"timeStamp": observed.strftime("%Y-%m-%dT%H:%M:%SZ"), "average": average, "maximum": maximum}
                for observed, average, maximum in points
            ],
        }])]}]}
        rows = parse_lun_batch(payload, [vm], {vm: {"0": target}}, DATA_DISK_METRICS, os_disk=False).rows
        self.assertEqual((rows[0]["latency_avg"], rows[0]["latency_peak"]), (2.0, 9.0))

    def test_synthetic_metrics_to_p95_of_hourly_peaks(self):
        start = datetime(2026, 9, 1, tzinfo=UTC)
        hours = 30
        read_ops = five_minute_points(
            start, hours,
            lambda hour, step: 2.0 + hour % 5 + step * 0.1 + (25.0 if step == 7 and hour % 6 == 0 else 0.0),
        )
        write_ops = five_minute_points(start, hours, lambda hour, step: 0.5)
        read_bytes = five_minute_points(start, hours, lambda hour, step: 3 * BYTES_PER_MIB)
        write_bytes = five_minute_points(start, hours, lambda hour, step: None if (hour, step) == (3, 3) else BYTES_PER_MIB)
        target = disk_id("synthetic-data-00")
        payload = {"values": [{
            "resourceid": target.upper(),
            "value": [
                metric("Composite Disk Read Operations/sec", [series(read_ops)]),
                metric("Composite Disk Write Operations/sec", [series(write_ops)]),
                metric("Composite Disk Read Bytes/sec", [series(read_bytes)]),
                metric("Composite Disk Write Bytes/sec", [series(write_bytes)]),
            ],
        }]}
        outcome = parse_disk_batch(payload, [target])
        self.assertEqual(outcome.succeeded, [target])
        self.assertEqual(len(outcome.rows), hours)
        self.assertTrue(all(row["samples"] == 12 for row in outcome.rows))

        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "flux.duckdb")
            database.init()
            end = start + timedelta(hours=hours)
            for _ in range(2):  # re-collecting a window replaces it
                store.store_round(
                    database, run_id="run-1", ingested_at=end,
                    io_rows=outcome.rows, io_windows=[([target], start, end)],
                    checkpoints=[(target, store.IO_STREAM, end, "covered", "Collected.")],
                )
            with database.connect(read_only=True) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM disk_io_hourly").fetchone()[0], hours)
            result = store.window_statistics(database, start=start, end=end)[target]
            checkpoint = store.load_checkpoints(database, store.IO_STREAM)[target]

        values = [value for _, value in read_ops]
        peaks = [max(values[index : index + 12]) for index in range(0, len(values), 12)]
        self.assertEqual(result["hours"], hours)
        self.assertAlmostEqual(result["readIopsP95"], _percentile(peaks, 0.95), places=9)
        self.assertAlmostEqual(result["readIopsAvg"], mean(values), places=9)
        self.assertAlmostEqual(result["readIopsMax"], max(values), places=9)
        self.assertAlmostEqual(result["writeIopsP95"], 0.5)
        self.assertAlmostEqual(result["readMbpsP95"], 3.0)
        self.assertAlmostEqual(result["writeMbpsAvg"], 1.0)
        self.assertEqual(parse_time(checkpoint), end)

    def test_lun_latency_uses_hourly_averages_and_spikes_use_peaks(self):
        start = datetime(2026, 9, 1, tzinfo=UTC)
        vm = vm_id("synthetic-vm")
        data_disk, os_disk = disk_id("synthetic-data-00"), disk_id("synthetic-os")
        lun_map = {vm: {"0": data_disk, "os": os_disk}}
        latency = five_minute_points(start, 20, lambda hour, step: 1.0 + hour % 4 + (30.0 if step == 0 and hour % 10 == 0 else 0.0))
        other = five_minute_points(start, 20, lambda hour, step: 99.0)
        queue = five_minute_points(start, 20, lambda hour, step: 0.1)
        data_payload = {"values": [{"resourceid": vm, "value": [
            metric("Data Disk Latency", [series(latency, "0"), series(other, "1")]),
            metric("Data Disk Queue Depth", [series(queue, "0")]),
        ]}]}
        os_payload = {"values": [{"resourceid": vm, "value": [
            metric("OS Disk Latency", [series(queue)]),
        ]}]}
        data_outcome = parse_lun_batch(data_payload, [vm], lun_map, DATA_DISK_METRICS, os_disk=False)
        os_outcome = parse_lun_batch(os_payload, [vm], lun_map, {"OS Disk Latency": "latency"}, os_disk=True)
        self.assertEqual({row["disk_id"] for row in data_outcome.rows}, {data_disk})
        self.assertEqual({row["lun"] for row in os_outcome.rows}, {"os"})
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "flux.duckdb")
            database.init()
            end = start + timedelta(hours=20)
            store.store_round(
                database, run_id="run-1", ingested_at=end,
                lun_rows=data_outcome.rows + os_outcome.rows, lun_windows=[([vm], start, end)],
            )
            result = store.window_statistics(database, start=start, end=end)
        values = [value for _, value in latency]
        hourly_means = [mean(values[index : index + 12]) for index in range(0, len(values), 12)]
        hourly_peaks = [max(values[index : index + 12]) for index in range(0, len(values), 12)]
        self.assertEqual(result[data_disk]["latencyHours"], 20)
        self.assertAlmostEqual(result[data_disk]["latencyP95"], _percentile(hourly_means, 0.95), places=9)
        self.assertAlmostEqual(result[data_disk]["latencySpikeP95"], _percentile(hourly_peaks, 0.95), places=9)
        self.assertAlmostEqual(result[data_disk]["queueP95"], 0.1)
        self.assertAlmostEqual(result[os_disk]["latencyP95"], 0.1)
        self.assertEqual(result[data_disk]["hours"], 0)

    def test_disks_without_metrics_are_checkpointed_and_missing_results_fail(self):
        quiet, missing = disk_id("quiet"), disk_id("missing")
        payload = {"values": [{"resourceid": quiet, "value": [
            metric(name, [{"metadatavalues": [], "data": []}]) for name in DISK_METRICS
        ]}]}
        outcome = parse_disk_batch(payload, [quiet, missing])
        self.assertEqual(outcome.succeeded, [quiet])
        self.assertEqual(outcome.empty, [quiet])
        self.assertIn(missing, outcome.failed)
        errored = parse_disk_batch({"values": [{"resourceid": quiet, "value": [
            {"name": {"value": name}, "errorCode": "ResourceNotFound", "errorMessage": "gone"} for name in DISK_METRICS
        ]}]}, [quiet])
        self.assertEqual(errored.failed, {quiet: "gone"})

    def test_retention_prune(self):
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "flux.duckdb")
            database.init()
            now = datetime(2026, 9, 12, tzinfo=UTC)
            rows = [
                {"disk_id": disk_id("a"), "hour_start": now - timedelta(days=days), "samples": 12,
                 "read_iops_avg": 1.0, "read_iops_peak": 2.0}
                for days in (1, 34, 36, 40)
            ]
            store.store_round(database, run_id="run", ingested_at=now, io_rows=rows)
            pruned = store.prune_rollups(database, cutoff=now - timedelta(days=35))
            self.assertEqual(pruned["disk_io_hourly"], 2)
            with database.connect(read_only=True) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM disk_io_hourly").fetchone()[0], 2)


class PlanningTests(unittest.TestCase):
    def test_windows_backfill_resume_and_respect_retention(self):
        config = CollectionConfig(backfill_days=30, max_window_hours=24, overlap_hours=1).normalized()
        end = datetime(2026, 9, 12, 6, tzinfo=UTC)
        fresh = target_windows(None, end, config)
        self.assertEqual(len(fresh), 30)
        self.assertEqual(fresh[0][0], end - timedelta(days=30))
        self.assertEqual(fresh[-1][1], end)
        resumed = target_windows(end - timedelta(hours=3), end, config)
        self.assertEqual(resumed, [(end - timedelta(hours=4), end)])
        stale = target_windows(end - timedelta(days=40), end, config)
        self.assertEqual(stale[0][0], end - timedelta(days=35))
        self.assertEqual(target_windows(end, end, CollectionConfig(overlap_hours=0)), [])
        self.assertEqual(CollectionConfig(retention_days=10).normalized().retention_days, 35)

    def test_rounds_batch_by_subscription_and_region_in_fifties(self):
        config = CollectionConfig(backfill_days=2, max_window_hours=24).normalized()
        end = datetime(2026, 9, 12, tzinfo=UTC)
        targets = [{"id": disk_id(f"d{index}"), "subscriptionId": SUB, "region": "westus3"} for index in range(120)]
        targets.append({"id": disk_id("eu"), "subscriptionId": SUB, "region": "northeurope"})
        rounds = plan_rounds(targets, {disk_id("d0"): end - timedelta(hours=1)}, end, config)
        self.assertEqual(len(rounds), 2)
        first = rounds[0]
        self.assertEqual(sorted(len(batch.ids) for batch in first), [1, 1, 19, 50, 50])
        self.assertEqual({batch.region for batch in first}, {"westus3", "northeurope"})
        self.assertEqual(sum(len(batch.ids) for batch in rounds[1]), 120)


class FakeMetrics:
    """metrics:getBatch in its documented shape, from a value function."""

    def __init__(self, disk_values=None, lun_values=None, fail=""):
        self.disk_values = disk_values or {}
        self.lun_values = lun_values or {}
        self.fail = fail
        self.requests = []

    def __call__(self, request):
        url = urlparse(request.full_url)
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        body = json.loads(request.data)
        self.requests.append({"host": url.netloc, "path": url.path, "query": query,
                              "ids": body["resourceids"], "auth": request.get_header("Authorization")})
        if self.fail:
            raise TelemetryError(self.fail)
        start, end = parse_time(query["starttime"]), parse_time(query["endtime"])
        hours = int((end - start).total_seconds() // 3600)
        names = query["metricnames"].split(",")
        values = []
        for resource in body["resourceids"]:
            metrics = []
            for name in names:
                timeseries = []
                if query["metricnamespace"] == "microsoft.compute/disks":
                    function = self.disk_values.get((resource, name))
                    if function:
                        timeseries.append(series(five_minute_points(start, hours, function)))
                else:
                    for lun, function in self.lun_values.get((resource, name), {}).items():
                        if ("filter" in query) == (lun != "os"):
                            timeseries.append(series(five_minute_points(start, hours, function), None if lun == "os" else lun))
                metrics.append(metric(name, timeseries))
            values.append({"resourceid": resource, "value": metrics})
        return {"values": values}


class FakeGraph:
    def __init__(self, disks, vms):
        self.pages = {"disks": [disks[:2], disks[2:]], "vms": [vms]}
        self.bodies = []

    def __call__(self, request):
        body = json.loads(request.data)
        self.bodies.append(body)
        pages = self.pages["disks" if "microsoft.compute/disks" in body["query"] else "vms"]
        index = int(body["options"].get("$skipToken") or 0)
        payload = {"data": pages[index], "count": len(pages[index])}
        if index + 1 < len(pages):
            payload["$skipToken"] = str(index + 1)
        return payload


def synthetic_estate():
    def disk_row(name, size, state, **extra):
        row = {"diskId": disk_id(name), "name": name, "subscriptionId": SUB, "resourceGroup": "rg-synthetic",
               "region": "westus3", "skuName": "Premium_LRS", "sizeGib": size, "tier": "",
               "provisionedIops": {128: 500, 256: 1100, 1024: 5000}[size],
               "provisionedMbps": {128: 100, 256: 125, 1024: 200}[size],
               "diskState": state, "burstingEnabled": False, "managedBy": "", "tags": None}
        row.update(extra)
        return row

    disks = [
        disk_row("quiet-data-00", 128, "Attached", managedBy=vm_id("vm-quiet")),
        disk_row("busy-os", 1024, "Attached", managedBy=vm_id("vm-busy")),
        disk_row("parked-data-00", 256, "Reserved", managedBy=vm_id("vm-parked")),
        disk_row("quiet-data-00-ASRReplica", 128, "Unattached"),
        disk_row("orphan-data", 128, "Unattached"),
    ]
    vms = [
        {"vmId": vm_id("vm-quiet"), "vmName": "vm-quiet", "subscriptionId": SUB, "region": "westus3",
         "powerState": "PowerState/running", "osDiskId": disk_id("standard-os"),
         "dataDisks": [{"lun": 0, "managedDisk": {"id": disk_id("quiet-data-00")}}]},
        {"vmId": vm_id("vm-busy"), "vmName": "vm-busy", "subscriptionId": SUB, "region": "westus3",
         "powerState": "PowerState/running", "osDiskId": disk_id("busy-os"), "dataDisks": []},
        {"vmId": vm_id("vm-parked"), "vmName": "vm-parked", "subscriptionId": SUB, "region": "westus3",
         "powerState": "PowerState/deallocated", "osDiskId": "",
         "dataDisks": json.dumps([{"lun": 0, "managedDisk": {"id": disk_id("parked-data-00")}}])},
    ]
    return disks, vms


def synthetic_prices():
    rows = []
    for tier, premium, standard in ((10, 30.0, 12.0), (15, 50.0, 25.0), (30, 150.0, 70.0)):
        for family, letter, price in (("Premium", "P", premium), ("Standard", "E", standard)):
            rows.append([f"synthetic-{letter}{tier}", f"{letter}{tier} LRS Disk", "Storage",
                         f"{family} SSD Managed Disks - {letter}{tier} LRS - US West 3", "", "1/Month",
                         "Consumption", price, None, None, "USD", "", "01/01/2026 00:00:00"])
    rows.append(["synthetic-ops", "Disk Operations", "Storage", "Standard SSD Managed Disks - LRS - US West 3", "",
                 "10K", "Consumption", 0.002, None, None, "USD", "", "01/01/2026 00:00:00"])
    return rows


class ClientTests(unittest.TestCase):
    def test_getbatch_request_shape(self):
        transport = FakeMetrics()
        credential = Credential()
        client = MetricsBatchClient(credential, transport=transport)
        start = datetime(2026, 9, 1, tzinfo=UTC)
        batch = MetricBatch(SUB, "westus3", start, start + timedelta(hours=24), (disk_id("a"),))
        client.fetch_disk_io(batch)
        client.fetch_luns(MetricBatch(SUB, "westus3", start, start + timedelta(hours=24), (vm_id("v"),)), {})
        disk_call, data_call, os_call = transport.requests
        self.assertEqual(disk_call["host"], "westus3.metrics.monitor.azure.com")
        self.assertEqual(disk_call["path"], f"/subscriptions/{SUB}/metrics:getBatch")
        self.assertEqual(disk_call["query"]["interval"], "PT5M")
        self.assertEqual(disk_call["query"]["aggregation"], "average,maximum")
        self.assertEqual(disk_call["query"]["metricnamespace"], "microsoft.compute/disks")
        self.assertEqual(disk_call["query"]["metricnames"].split(","), list(DISK_METRICS))
        self.assertEqual(disk_call["query"]["starttime"], "2026-09-01T00:00:00.000Z")
        self.assertEqual(disk_call["ids"], [disk_id("a")])
        self.assertEqual(disk_call["auth"], "Bearer synthetic-token")
        self.assertEqual(data_call["query"]["metricnamespace"], "microsoft.compute/virtualmachines")
        self.assertEqual(data_call["query"]["filter"], "LUN eq '*'")
        self.assertNotIn("filter", os_call["query"])
        self.assertEqual(credential.scopes, ["https://metrics.monitor.azure.com/.default"])
        self.assertEqual(client.calls, 3)

    def test_resource_graph_pages_and_inventory_join(self):
        disks, vms = synthetic_estate()
        transport = FakeGraph(disks, vms)
        client = ResourceGraphClient(Credential(), "https://management.azure.com", transport=transport)
        inventory = fetch_inventory(client, [SUB], {SUB: "Synthetic subscription"})
        self.assertEqual(len(transport.bodies), 3)
        self.assertEqual(transport.bodies[1]["options"]["$skipToken"], "1")
        self.assertEqual(transport.bodies[0]["subscriptions"], [SUB])
        by_name = {item["name"]: item for item in inventory}
        self.assertEqual(by_name["quiet-data-00"]["lun"], "0")
        self.assertEqual(by_name["quiet-data-00"]["vmName"], "vm-quiet")
        self.assertEqual(by_name["busy-os"]["lun"], "os")
        self.assertEqual(by_name["parked-data-00"]["group"], RESERVED)
        self.assertEqual(by_name["quiet-data-00-ASRReplica"]["group"], ASR_REPLICA)
        self.assertEqual(by_name["orphan-data"]["group"], UNATTACHED)
        self.assertEqual(by_name["quiet-data-00"]["subscriptionName"], "Synthetic subscription")
        targets, lun_map = lun_targets(inventory)
        self.assertEqual({item["id"] for item in targets}, {vm_id("vm-quiet"), vm_id("vm-busy"), vm_id("vm-parked")})
        self.assertEqual(lun_map[vm_id("vm-busy")], {"os": disk_id("busy-os")})


class JobTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "flux.duckdb")
        self.database.init()
        # opportunities() reads the materialized *_current tables, which
        # init() leaves to refresh_current_views() (safe on a small file).
        self.database.refresh_current_views()
        with self.database.connect() as db:
            db.executemany("INSERT INTO price_sheet_current VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", synthetic_prices())
        disks, vms = synthetic_estate()
        self.graph = FakeGraph(disks, vms)
        read = "Composite Disk Read Operations/sec"
        write = "Composite Disk Write Operations/sec"
        read_bytes = "Composite Disk Read Bytes/sec"
        write_bytes = "Composite Disk Write Bytes/sec"
        self.metrics = FakeMetrics(
            disk_values={
                (disk_id("quiet-data-00"), read): lambda hour, step: 3.0 + (2.0 if step == 6 else 0.0),
                (disk_id("quiet-data-00"), write): lambda hour, step: 1.0,
                (disk_id("quiet-data-00"), read_bytes): lambda hour, step: 0.2 * BYTES_PER_MIB,
                (disk_id("quiet-data-00"), write_bytes): lambda hour, step: 0.1 * BYTES_PER_MIB,
                (disk_id("busy-os"), read): lambda hour, step: 700.0,
                (disk_id("busy-os"), write): lambda hour, step: 5.0,
                (disk_id("busy-os"), read_bytes): lambda hour, step: 5 * BYTES_PER_MIB,
                (disk_id("busy-os"), write_bytes): lambda hour, step: BYTES_PER_MIB,
            },
            lun_values={
                (vm_id("vm-quiet"), "Data Disk Latency"): {"0": lambda hour, step: 2.0, "3": lambda hour, step: 80.0},
                (vm_id("vm-quiet"), "Data Disk Queue Depth"): {"0": lambda hour, step: 0.05},
                (vm_id("vm-busy"), "OS Disk Latency"): {"os": lambda hour, step: 4.0},
                (vm_id("vm-busy"), "OS Disk Queue Depth"): {"os": lambda hour, step: 0.2},
            },
        )
        self.config = CollectionConfig(backfill_days=2, max_window_hours=24).normalized()

    def tearDown(self):
        self.temp.cleanup()

    def run_job(self, now, metrics=None):
        return run_disk_tiering(
            self.database, credential=Credential(), subscription_ids=[SUB],
            subscription_labels={SUB: "Synthetic subscription"}, config=self.config,
            now=now, arg_transport=self.graph, metrics_transport=metrics or self.metrics,
            log=lambda message: None,
        )

    def test_job_collects_assesses_and_surfaces_opportunities(self):
        now = datetime(2026, 9, 12, 6, 30, tzinfo=UTC)
        result = self.run_job(now)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["diskCount"], 5)
        self.assertEqual(result["collection"]["pendingDisks"], 0)
        run, records = store.load_current(self.database)
        by_name = {record["diskName"]: record for record in records}

        quiet = by_name["quiet-data-00"]
        self.assertEqual(quiet["hours"], 48)
        self.assertEqual(quiet["latencyHours"], 48)
        self.assertEqual(quiet["status"], STRONG_CANDIDATE)
        self.assertAlmostEqual(quiet["readIopsP95"], 5.0)
        transactions = (3.0 + 2.0 / 12 + 1.0) * 730 * 3600 * 20 / 100_000_000
        self.assertEqual(quiet["monthlySavings"], round(30.0 - 12.0 - transactions, 2))
        self.assertTrue(quiet["opportunityEligible"])

        busy = by_name["busy-os"]
        self.assertEqual(busy["proposedTier"], KEEP_PREMIUM)
        self.assertAlmostEqual(busy["latencyP95"], 4.0)
        self.assertFalse(busy["opportunityEligible"])
        self.assertEqual(by_name["parked-data-00"]["status"], NO_METRICS)
        self.assertEqual(by_name["parked-data-00"]["monthlySavings"], 25.0)
        self.assertTrue(by_name["quiet-data-00-ASRReplica"]["opportunityEligible"])
        self.assertFalse(by_name["orphan-data"]["opportunityEligible"])

        opportunities = self.database.opportunities(kind="flux_disk_tier_down", limit=50)
        # Resource IDs are stored lower-case, as everywhere else in Flux.
        self.assertEqual(
            {item["resourceId"] for item in opportunities["items"]},
            {disk_id(name).lower() for name in ("quiet-data-00", "parked-data-00", "quiet-data-00-ASRReplica")},
        )
        item = next(entry for entry in opportunities["items"] if entry["resourceId"] == disk_id("quiet-data-00"))
        self.assertEqual(item["kind"], "disk_tier_down")
        self.assertEqual(item["source"], "flux_intelligence")
        self.assertEqual(item["estimatedMonthlySavings"], quiet["monthlySavings"])
        self.assertEqual(item["recommendedSku"], "StandardSSD_LRS E10")
        self.assertEqual(item["monthlyGrossSavings"], quiet["monthlySavings"])

        report = store.build_report(self.database)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["summary"]["headline"]["switchNowAttached"]["disks"], 1)
        self.assertEqual(report["summary"]["headline"]["asrDecision"]["annualSavings"], 18.0 * 12)
        what_if = store.build_report(self.database, overrides={"strong_max_utilization": 0.0, "review_max_utilization": 0.0})
        self.assertEqual(next(i for i in what_if["items"] if i["diskName"] == "quiet-data-00")["status"], "Keep / Validate")
        with self.assertRaises(ValueError):
            store.build_report(self.database, overrides={"strong_max_utilization": 0.5, "review_max_utilization": 0.1})

        # A later run resumes from the checkpoints instead of backfilling.
        self.metrics.requests.clear()
        second = self.run_job(now + timedelta(hours=6))
        disk_calls = [entry for entry in self.metrics.requests if entry["query"]["metricnamespace"] == "microsoft.compute/disks"]
        self.assertEqual({entry["query"]["starttime"] for entry in disk_calls}, {"2026-09-12T05:00:00.000Z"})
        self.assertEqual(second["status"], "succeeded")
        with self.database.connect(read_only=True) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM disk_io_hourly WHERE disk_id = ?", [disk_id("quiet-data-00")]).fetchone()[0],
                54,
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM opportunity_valuation_snapshots_v2 WHERE opportunity_type = 'disk_tier_down'").fetchone()[0],
                3,
            )
            self.assertEqual(db.execute("SELECT count(*) FROM disk_tier_runs").fetchone()[0], 2)

    def test_failed_metrics_do_not_advance_checkpoints_or_record_an_assessment(self):
        failing = FakeMetrics(fail="HTTP 403: AuthorizationFailed")
        with self.assertRaises(RuntimeError) as raised:
            self.run_job(datetime(2026, 9, 12, 6, 30, tzinfo=UTC), metrics=failing)
        self.assertIn("AuthorizationFailed", str(raised.exception))
        self.assertEqual(store.load_checkpoints(self.database, store.IO_STREAM), {})
        self.assertEqual(store.load_current(self.database), (None, []))
        self.assertLessEqual(len(failing.requests), 6)

    def test_opportunities_skip_the_branch_when_the_view_is_absent(self):
        with self.database.connect() as db:
            db.execute("DROP VIEW disk_tier_assessments_current")
            self.assertEqual(store.opportunity_branch_sql(db), "")
        self.database.opportunities(limit=5)
        self.assertEqual(store.build_report(self.database)["status"], "not_collected")


if __name__ == "__main__":
    unittest.main()
