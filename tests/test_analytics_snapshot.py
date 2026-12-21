import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from api.analytics_snapshot import (
    PUBLICATION_LEASE,
    AnalyticsSnapshotManager,
    LocalSnapshotStorage,
    SnapshotPublisher,
    SnapshotValidationError,
    _sha256,
    validate_candidate,
)
from api.database import FluxDatabase


class AnalyticsSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        root = Path(self.temp.name)
        self.database = FluxDatabase(root / "flux.duckdb")
        self.database.init()
        self.storage = LocalSnapshotStorage(root / "snapshots")
        self.cache = root / "snapshot-cache"
        self.publisher = SnapshotPublisher(self.database, self.storage, retention=2)
        self.manager = AnalyticsSnapshotManager(
            self.database, self.storage, self.cache
        )

    def tearDown(self):
        self.database.attach_read_snapshot(None)
        self.temp.cleanup()

    def test_publish_creates_approved_publication_with_checksum(self):
        publication = self.publisher.publish()
        self.assertIsNotNone(publication)
        self.assertEqual(publication["status"], "approved")
        self.assertEqual(publication["version"], 1)
        self.assertTrue(publication["checksum"])
        self.assertIn("resource_snapshots", publication["rowCounts"])
        stored = self.storage.directory / publication["fileName"]
        self.assertTrue(stored.exists())
        latest = self.database.latest_analytics_publication()
        self.assertEqual(latest["version"], 1)
        self.assertEqual(latest["checksum"], publication["checksum"])

    def test_corrupt_candidate_is_rejected_and_not_approved(self):
        with self.assertRaises(SnapshotValidationError):
            corrupt = Path(self.temp.name) / "corrupt.duckdb"
            corrupt.write_bytes(b"not a duckdb file")
            validate_candidate(corrupt)
        self.assertIsNone(self.database.latest_analytics_publication())

    def test_manager_adopts_approved_snapshot_and_routes_reads(self):
        self.publisher.publish()
        adopted = self.manager.refresh_once()
        self.assertTrue(adopted)
        self.assertEqual(self.manager.active_version, 1)
        self.assertIsNotNone(self.database.read_snapshot_path)
        # Reads served from the immutable snapshot do not see later writes
        # to the mutable database until the next publication is adopted.
        overview_before = self.database.overview()
        self.assertEqual(overview_before["summary"]["resourceCount"], 0)

    def test_manager_swaps_to_newer_version_and_reads_new_data(self):
        self.publisher.publish()
        self.manager.refresh_once()
        self.database.attach_read_snapshot(None)
        self.database.seed_demo()
        self.database.attach_read_snapshot(
            self.cache / "flux-analytics-00000001.duckdb"
        )
        self.assertEqual(
            self.database.overview()["summary"]["resourceCount"], 0
        )
        self.publisher.publish()
        self.assertTrue(self.manager.refresh_once())
        self.assertEqual(self.manager.active_version, 2)
        self.assertGreater(
            self.database.overview()["summary"]["resourceCount"], 0
        )

    def test_refresh_is_idempotent_for_current_version(self):
        self.publisher.publish()
        self.assertTrue(self.manager.refresh_once())
        self.assertFalse(self.manager.refresh_once())

    def test_tampered_cached_copy_is_replaced_by_a_fresh_download(self):
        publication = self.publisher.publish()
        tampered = self.cache / publication["fileName"]
        self.cache.mkdir(parents=True, exist_ok=True)
        self.storage.download(publication["fileName"], tampered)
        with tampered.open("ab") as stream:
            stream.write(b"tamper")
        # The cached file is not the published one: it is discarded and the
        # version downloaded once more, which here yields the good copy.
        self.assertTrue(self.manager.refresh_once())
        self.assertEqual(self.manager.active_version, publication["version"])
        self.assertEqual(_sha256(tampered), publication["checksum"])

    def test_retention_prunes_oldest_approved_publications(self):
        first = self.publisher.publish()
        self.publisher.publish()
        third = self.publisher.publish()
        latest = self.database.latest_analytics_publication()
        self.assertEqual(latest["version"], third["version"])
        self.assertFalse(
            (self.storage.directory / first["fileName"]).exists()
        )

    def test_no_publication_leaves_direct_reads(self):
        self.assertFalse(self.manager.refresh_once())
        self.assertIsNone(self.database.read_snapshot_path)
        overview = self.database.overview()
        self.assertEqual(overview["summary"]["resourceCount"], 0)


if __name__ == "__main__":
    unittest.main()


class PublicationPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        root = Path(self.temp.name)
        self.database = FluxDatabase(root / "flux.duckdb")
        self.database.init()
        self.storage = LocalSnapshotStorage(root / "snapshots")

    def tearDown(self):
        self.temp.cleanup()

    def test_publication_bursts_coalesce_within_interval(self):
        publisher = SnapshotPublisher(
            self.database, self.storage, retention=5,
            min_interval_seconds=600,
        )
        first = publisher.publish()
        self.assertEqual(first["status"], "approved")
        second = publisher.publish()
        self.assertEqual(second["status"], "coalesced")
        self.assertEqual(second["version"], first["version"])
        # Force bypasses coalescing for operator-driven publication.
        forced = publisher.publish(force=True)
        self.assertEqual(forced["status"], "approved")
        self.assertEqual(forced["version"], first["version"] + 1)

    def test_publication_records_duration(self):
        publisher = SnapshotPublisher(self.database, self.storage, retention=5)
        publication = publisher.publish()
        self.assertGreaterEqual(publication["durationMs"], 0)
        latest = self.database.latest_analytics_publication()
        self.assertEqual(latest["version"], publication["version"])

    def test_tiered_retention_keeps_newest_daily_versions(self):
        from datetime import timedelta

        from api.database import utc_now

        for version in (1, 2, 3, 4):
            self.database.record_analytics_publication(
                status="approved",
                file_name=f"flux-analytics-{version:08d}.duckdb",
                checksum=f"sum-{version}",
                file_size_bytes=1,
                row_counts={},
                version=version,
            )
        # Versions 1-2 belong to the prior UTC day.
        with self.database.operational_connect() as db:
            db.execute(
                "UPDATE analytics_publications SET generated_at = ? "
                "WHERE version <= 2",
                [utc_now() - timedelta(days=1)],
            )
            db.commit()

        stale = self.database.prune_analytics_publications(
            keep=2, daily_retention_days=14
        )

        with self.database.operational_connect(read_only=True) as db:
            kept = sorted(
                int(r[0]) for r in db.execute(
                    "SELECT version FROM analytics_publications "
                    "WHERE status = 'approved'"
                ).fetchall()
            )
        # Newest 2 (v3, v4) plus newest of the prior day (v2); v1 pruned.
        self.assertEqual(kept, [2, 3, 4])
        self.assertEqual(stale, ["flux-analytics-00000001.duckdb"])

    def test_prune_without_daily_tier_keeps_only_newest(self):
        for version in (1, 2, 3):
            self.database.record_analytics_publication(
                status="approved",
                file_name=f"flux-analytics-{version:08d}.duckdb",
                checksum=f"sum-{version}",
                file_size_bytes=1,
                row_counts={},
                version=version,
            )
        stale = self.database.prune_analytics_publications(keep=2)
        self.assertEqual(stale, ["flux-analytics-00000001.duckdb"])


class SnapshotRegressionGateTests(unittest.TestCase):
    """Gates added after the 2026-07-31 outage, where a snapshot with a torn
    column segment passed validation and then crashed the web."""

    def test_emptied_critical_table_is_rejected(self):
        from api.analytics_snapshot import _reject_catastrophic_regression

        previous = {
            "version": 17,
            "rowCounts": json.dumps({"resources_current": 4836, "costs_current": 12}),
        }
        # A wiped working copy is structurally valid but must never publish.
        with self.assertRaises(SnapshotValidationError) as raised:
            _reject_catastrophic_regression(
                {"resources_current": 0, "costs_current": 12}, previous
            )
        self.assertIn("resources_current", str(raised.exception))

    def test_growth_and_first_publication_are_allowed(self):
        from api.analytics_snapshot import _reject_catastrophic_regression

        previous = {"version": 17, "rowCounts": json.dumps({"resources_current": 10})}
        _reject_catastrophic_regression({"resources_current": 11}, previous)
        # No prior approved publication: nothing to regress against.
        _reject_catastrophic_regression({"resources_current": 0}, None)

    def test_validation_scans_every_materialized_table(self):
        """The two tables corrupted on 2026-07-31 must now be covered."""
        from api.analytics_snapshot import _CRITICAL_CURRENT

        for name in ("opportunity_valuation_current", "rule_opportunities_current"):
            self.assertIn(name, _CRITICAL_CURRENT)

    def test_regression_gate_reads_the_decoded_publication_row(self):
        """latest_analytics_publication() returns rowCounts as a dict; the
        gate must not silently skip it (json.loads on a dict raised TypeError
        and the gate returned without checking)."""
        from api.analytics_snapshot import _reject_catastrophic_regression

        previous = {"version": 17, "rowCounts": {"resources_current": 4836}}
        with self.assertRaises(SnapshotValidationError):
            _reject_catastrophic_regression({"resources_current": 0}, previous)


class _FaultyStorage(LocalSnapshotStorage):
    """Local storage whose downloads and reported properties can be faulted."""

    def __init__(self, directory: Path):
        super().__init__(directory)
        self.downloads: list[str] = []
        self.deleted: list[str] = []
        # name -> number of upcoming downloads to truncate to half size
        self.truncate: dict[str, int] = {}
        # add this many bytes to the size get_properties reports
        self.size_lie = 0

    def download(self, name: str, target: Path) -> None:
        self.downloads.append(name)
        super().download(name, target)
        if self.truncate.get(name, 0) > 0:
            self.truncate[name] -= 1
            with target.open("r+b") as stream:
                stream.truncate(target.stat().st_size // 2)

    def get_properties(self, name: str) -> dict:
        properties = super().get_properties(name)
        properties["size"] += self.size_lie
        return properties

    def delete(self, name: str) -> None:
        self.deleted.append(name)
        super().delete(name)

    def corrupt_in_place(self, name: str) -> None:
        """Flip bytes inside the stored object without changing its size."""
        with (self.directory / name).open("r+b") as stream:
            stream.seek(4096)
            original = stream.read(64)
            stream.seek(4096)
            stream.write(bytes(b ^ 0xFF for b in original))


class AdoptionFallbackTests(unittest.TestCase):
    """The 2026-09-13 incident: the newest approved publication (431) failed
    its checksum on every web instance and the read path stayed empty for 35
    minutes although 430 was still in storage."""

    def setUp(self):
        self.temp = TemporaryDirectory()
        root = Path(self.temp.name)
        self.database = FluxDatabase(root / "flux.duckdb")
        self.database.init()
        self.storage = _FaultyStorage(root / "snapshots")
        self.cache = root / "snapshot-cache"
        self.publisher = SnapshotPublisher(self.database, self.storage, retention=5)
        self.manager = AnalyticsSnapshotManager(self.database, self.storage, self.cache)

    def tearDown(self):
        self.database.attach_read_snapshot(None)
        self.temp.cleanup()

    def cached(self) -> list[str]:
        return sorted(path.name for path in self.cache.glob("flux-analytics-*.duckdb"))

    def publication(self, version: int) -> dict:
        return next(
            item
            for item in self.database.approved_analytics_publications(limit=10)
            if item["version"] == version
        )

    def test_newest_unservable_version_falls_back_to_the_older_one(self):
        older = self.publisher.publish()
        newest = self.publisher.publish(force=True)
        self.storage.corrupt_in_place(newest["fileName"])

        with self.assertLogs("flux.analytics_snapshot", level="ERROR") as logs:
            self.assertTrue(self.manager.refresh_once())

        self.assertEqual(self.manager.active_version, older["version"])
        self.assertEqual(self.cached(), [older["fileName"]])
        # The bad version was downloaded once more before being given up on.
        self.assertEqual(
            self.storage.downloads,
            [newest["fileName"], newest["fileName"], older["fileName"]],
        )
        self.assertTrue(
            any(f"version {newest['version']}" in line and "unservable" in line
                for line in logs.output)
        )
        flagged = self.publication(newest["version"])
        self.assertEqual(flagged["status"], "approved")
        self.assertEqual(flagged["unservableCount"], 1)
        self.assertTrue(flagged["message"].startswith("unservable: sha256 "))
        self.assertEqual(self.publication(older["version"])["unservableCount"], 0)
        # The rejected version is not downloaded again on later ticks.
        downloads = len(self.storage.downloads)
        self.assertFalse(self.manager.refresh_once())
        self.assertEqual(len(self.storage.downloads), downloads)
        # A newer good version supersedes it and is adopted normally.
        good = self.publisher.publish(force=True)
        self.assertTrue(self.manager.refresh_once())
        self.assertEqual(self.manager.active_version, good["version"])

    def test_truncated_download_is_retried_once_and_then_served(self):
        publication = self.publisher.publish()
        self.storage.truncate[publication["fileName"]] = 1

        self.assertTrue(self.manager.refresh_once())

        self.assertEqual(self.manager.active_version, publication["version"])
        self.assertEqual(self.storage.downloads, [publication["fileName"]] * 2)
        self.assertEqual(self.publication(publication["version"])["unservableCount"], 0)

    def test_download_truncated_twice_is_unservable_and_falls_back(self):
        older = self.publisher.publish()
        newest = self.publisher.publish(force=True)
        self.storage.truncate[newest["fileName"]] = 2

        self.assertTrue(self.manager.refresh_once())

        self.assertEqual(self.manager.active_version, older["version"])
        flagged = self.publication(newest["version"])
        self.assertEqual(flagged["unservableCount"], 1)
        self.assertIn("truncated download", flagged["message"])

    def test_upload_verification_rejects_a_blob_that_differs_from_the_candidate(self):
        self.storage.size_lie = 1

        self.assertIsNone(self.publisher.publish())

        self.assertIsNone(self.database.latest_analytics_publication())
        self.assertEqual(len(self.storage.deleted), 1)
        name = self.storage.deleted[0]
        self.assertFalse((self.storage.directory / name).exists())
        with self.database.operational_connect(read_only=True) as db:
            row = db.execute(
                "SELECT status, file_name, message FROM analytics_publications"
            ).fetchone()
        self.assertEqual(row[0], "rejected")
        self.assertEqual(row[1], name)
        self.assertIn("upload verification failed: stored size", row[2])
        # Nothing to adopt, and the next publication gets a fresh version.
        self.assertFalse(self.manager.refresh_once())
        self.storage.size_lie = 0
        approved = self.publisher.publish(force=True)
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["fileName"], name.replace("00000001", "00000002"))

    def test_upload_carries_the_checksum_as_metadata(self):
        publication = self.publisher.publish()
        properties = self.storage.get_properties(publication["fileName"])
        self.assertEqual(properties["metadata"]["sha256"], publication["checksum"])
        self.assertEqual(properties["size"], publication["fileSizeBytes"])

    def test_prune_keeps_the_newest_servable_version(self):
        for version in (1, 2, 3, 4):
            self.database.record_analytics_publication(
                status="approved",
                file_name=f"flux-analytics-{version:08d}.duckdb",
                checksum=f"sum-{version}",
                file_size_bytes=1,
                row_counts={},
                version=version,
            )
        self.database.record_analytics_publication_observation(4, message="bad")
        self.database.record_analytics_publication_observation(3, message="bad")

        stale = self.database.prune_analytics_publications(keep=1)

        # Version 2 is what every instance serves while 3 and 4 are
        # unservable; retention alone would have kept only 4.
        self.assertEqual(
            stale, ["flux-analytics-00000003.duckdb", "flux-analytics-00000001.duckdb"]
        )
        kept = [item["version"] for item in self.database.approved_analytics_publications()]
        self.assertEqual(kept, [4, 2])

    def test_unservable_newest_publication_breaches_the_slo(self):
        from api.slo import DEFAULT_SLOS, evaluate_slo

        definition = next(item for item in DEFAULT_SLOS if item.key == "unservable_snapshot")
        older = self.publisher.publish()
        newest = self.publisher.publish(force=True)
        measurements = self.database.slo_measurements(initial_days=1)
        self.assertEqual(measurements["unservable_snapshot"], 0.0)
        self.assertEqual(evaluate_slo(definition, 0.0)["state"], "ok")

        self.storage.corrupt_in_place(newest["fileName"])
        self.assertTrue(self.manager.refresh_once())
        self.assertEqual(self.manager.active_version, older["version"])

        measurements = self.database.slo_measurements(initial_days=1)
        self.assertEqual(measurements["unservable_snapshot"], 1.0)
        self.assertEqual(evaluate_slo(definition, 1.0)["state"], "breach")


class _BlockingStorage(LocalSnapshotStorage):
    """Local storage whose upload parks until the test releases it, so a
    second publisher can be started while the first holds the lease."""

    def __init__(self, directory: Path):
        super().__init__(directory)
        self.uploading = threading.Event()
        self.release = threading.Event()

    def upload(self, source: Path, name: str, metadata=None) -> None:
        self.uploading.set()
        self.release.wait(timeout=30)
        super().upload(source, name, metadata)


class PublicationLeaseTests(unittest.TestCase):
    """Two publishers (snapshot job, sync worker, disk tiering) must never
    allocate the same version and upload to the same blob name: the SDK's
    block ids derive from the chunk offset, so both would write into one
    uncommitted block list and the first commit would publish a blob mixing
    the two candidates under one checksum (the 2026-09-13 version 431
    suspect)."""

    def setUp(self):
        self.temp = TemporaryDirectory()
        root = Path(self.temp.name)
        self.database = FluxDatabase(root / "flux.duckdb")
        self.database.init()
        self.root = root
        self.sleeps: list[float] = []

    def tearDown(self):
        self.database.attach_read_snapshot(None)
        self.temp.cleanup()

    def short_sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        time.sleep(min(seconds, 0.05))

    def test_second_publisher_yields_while_the_first_uploads(self):
        blocking = _BlockingStorage(self.root / "snapshots-a")
        first = SnapshotPublisher(self.database, blocking, lease_wait_seconds=5)
        second = SnapshotPublisher(
            self.database,
            LocalSnapshotStorage(self.root / "snapshots-b"),
            lease_wait_seconds=0.3,
            sleep=self.short_sleep,
        )
        allocations: list[int] = []
        original = self.database.next_analytics_publication_version

        def counting() -> int:
            version = original()
            allocations.append(version)
            return version

        results: dict[str, object] = {}
        with patch.object(
            self.database, "next_analytics_publication_version", side_effect=counting
        ):
            worker = threading.Thread(
                target=lambda: results.update(first=first.publish()), daemon=True
            )
            worker.start()
            self.assertTrue(blocking.uploading.wait(timeout=30))
            # The first publisher is mid-upload and holds the lease.
            with self.assertLogs("flux.analytics_snapshot", level="WARNING") as logs:
                yielded = second.publish()
            blocking.release.set()
            worker.join(timeout=60)

        self.assertEqual(yielded["status"], "coalesced")
        self.assertEqual(yielded["message"], "publication lease held elsewhere")
        self.assertTrue(any("yielded" in line for line in logs.output))
        self.assertGreaterEqual(len(self.sleeps), 1)
        published = results["first"]
        self.assertEqual(published["status"], "approved")
        self.assertEqual(published["version"], 1)
        # The version counter was consulted exactly once, by the holder.
        self.assertEqual(allocations, [1])
        self.assertEqual(self.database.next_analytics_publication_version(), 2)
        self.assertEqual(
            [item["version"] for item in self.database.approved_analytics_publications()],
            [1],
        )
        # Only the holder's storage received an object.
        self.assertEqual(
            [p.name for p in (self.root / "snapshots-b").glob("flux-analytics-*")], []
        )

    def test_publisher_waits_for_a_briefly_held_lease(self):
        publisher = SnapshotPublisher(
            self.database,
            LocalSnapshotStorage(self.root / "snapshots"),
            lease_wait_seconds=5,
            sleep=self.short_sleep,
        )
        acquired = threading.Event()

        def hold_lease() -> None:
            with self.database.singleton_lease(PUBLICATION_LEASE):
                acquired.set()
                time.sleep(0.3)

        holder = threading.Thread(target=hold_lease, daemon=True)
        holder.start()
        self.assertTrue(acquired.wait(timeout=5))

        publication = publisher.publish()

        holder.join(timeout=5)
        self.assertEqual(publication["status"], "approved")
        self.assertGreaterEqual(len(self.sleeps), 1)

    def test_zero_wait_yields_at_once_without_sleeping(self):
        publisher = SnapshotPublisher(
            self.database,
            LocalSnapshotStorage(self.root / "snapshots"),
            lease_wait_seconds=0,
            sleep=self.short_sleep,
        )
        with self.database.singleton_lease(PUBLICATION_LEASE):
            result = publisher.publish()
        self.assertEqual(result["status"], "coalesced")
        self.assertEqual(self.sleeps, [])
        self.assertIsNone(self.database.latest_analytics_publication())
