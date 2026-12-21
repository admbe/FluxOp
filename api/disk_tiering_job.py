"""flux-disk-tiering WebJob: collect disk metrics, then assess (docs/DISK-TIERING.md).

One run:

1. Reads the Premium SSD inventory and VM/LUN mapping from Resource Graph.
2. Collects 5-minute composite disk metrics and per-LUN latency and queue
   depth through ``metrics:getBatch`` from each target's checkpoint, in
   hour-aligned windows, storing hourly rollups and the advanced checkpoints
   in one DuckDB transaction per round. A per-run call and time budget lets a
   first backfill finish over several runs.
3. Prunes rollups past the retention window (at least 35 days).
4. Computes window statistics, prices each disk from the price sheet and
   records the assessment run plus its opportunity valuations.

The WebJob wrapper publishes an analytical snapshot afterwards, as every
data-writing job does.
"""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator, Mapping
from uuid import uuid4

from . import disk_tiering_store as store
from .disk_tiering import DiskPriceBook, Thresholds, build_record, evaluate, summarize
from .disk_tiering_collector import (
    CollectionConfig,
    MetricBatch,
    MetricsBatchClient,
    ResourceGraphClient,
    collection_end,
    disk_targets,
    fetch_inventory,
    lun_targets,
    plan_rounds,
    to_utc,
)
from .telemetry import TelemetryError

PARTIAL_FAILURE_RATIO = 0.25
BREAKER_FAILURES = 3
HEARTBEAT_SECONDS = 60


@contextmanager
def heartbeat(log: Callable[[str], None], message: Callable[[], str]) -> Iterator[None]:
    """Keep printing while Azure calls block.

    Kudu stops a triggered WebJob after 120 seconds without output, and one
    retried metrics call can take longer than that on its own.
    """
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(HEARTBEAT_SECONDS):
            try:
                log(message())
            except Exception:  # noqa: BLE001 - a heartbeat must never kill the job
                pass

    thread = threading.Thread(target=beat, name="disk-tiering-heartbeat", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=5)


class _Stream:
    def __init__(self, name: str, stream: str):
        self.name = name
        self.stream = stream
        self.batches = 0
        self.failed_batches = 0
        self.consecutive_failures = 0
        self.suspended = ""
        self.failed: dict[str, str] = {}
        self.covered: set[str] = set()
        self.empty: set[str] = set()
        self.warnings: list[str] = []

    def summary(self) -> dict[str, Any]:
        return {
            "batches": self.batches,
            "failedBatches": self.failed_batches,
            "suspended": self.suspended,
            "covered": len(self.covered),
            "noData": len(self.empty - self.covered),
            "failedTargets": len(self.failed),
            "firstErrors": list(dict.fromkeys(self.failed.values()))[:3],
            "warnings": self.warnings[:3],
        }


def run_disk_tiering(
    database: Any,
    *,
    credential: Any,
    subscription_ids: list[str],
    subscription_labels: Mapping[str, str] | None = None,
    management_endpoint: str = "https://management.azure.com",
    config: CollectionConfig | None = None,
    thresholds: Thresholds | None = None,
    now: datetime | None = None,
    arg_transport: Callable[..., dict[str, Any]] | None = None,
    metrics_transport: Callable[..., dict[str, Any]] | None = None,
    log: Callable[[str], None] = print,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    config = (config or CollectionConfig.from_env()).normalized()
    thresholds = thresholds or Thresholds.from_env()
    if thresholds.window_days > config.retention_days:
        thresholds = replace(thresholds, window_days=config.retention_days)
    now = to_utc(now or datetime.now(timezone.utc))
    started = clock()
    run_id = f"disk-tiering-{uuid4()}"

    inventory = fetch_inventory(
        ResourceGraphClient(credential, management_endpoint, transport=arg_transport),
        subscription_ids,
        subscription_labels,
    )
    log(f"Disk tiering: {len(inventory):,} Premium SSD disks in Azure Resource Graph.")

    end = collection_end(now, config)
    io_targets = disk_targets(inventory)
    vm_targets, lun_map = lun_targets(inventory)
    io_rounds = plan_rounds(io_targets, store.load_checkpoints(database, store.IO_STREAM), end, config)
    lun_rounds = plan_rounds(vm_targets, store.load_checkpoints(database, store.LUN_STREAM), end, config)
    metrics = MetricsBatchClient(credential, transport=metrics_transport)
    io = _Stream("disk I/O", store.IO_STREAM)
    lun = _Stream("LUN latency", store.LUN_STREAM)
    progress = {"rows": 0, "truncated": False}

    def over_budget() -> bool:
        return metrics.calls >= config.max_calls or clock() - started >= config.max_seconds

    def status_line() -> str:
        return (
            f"Disk tiering: {metrics.calls:,} metric calls, {progress['rows']:,} "
            "hourly rows stored so far."
        )

    with heartbeat(log, status_line):
        for index in range(max(len(io_rounds), len(lun_rounds))):
            io_rows: list[dict[str, Any]] = []
            lun_rows: list[dict[str, Any]] = []
            io_windows: list[tuple[list[str], datetime, datetime]] = []
            lun_windows: list[tuple[list[str], datetime, datetime]] = []
            checkpoints: list[tuple[str, str, datetime, str, str]] = []
            plans = (
                (io, io_rounds, metrics.fetch_disk_io, io_rows, io_windows),
                (lun, lun_rounds, lambda batch: metrics.fetch_luns(batch, lun_map), lun_rows, lun_windows),
            )
            for stream, rounds, fetch, rows, windows in plans:
                if index >= len(rounds):
                    continue
                for batch in rounds[index]:
                    if stream.suspended:
                        break
                    ids = tuple(item for item in batch.ids if item not in stream.failed)
                    if not ids:
                        continue
                    if over_budget():
                        progress["truncated"] = True
                        break
                    stream.batches += 1
                    try:
                        outcome = fetch(
                            MetricBatch(batch.subscription_id, batch.region, batch.start, batch.end, ids)
                        )
                    except (TelemetryError, OSError, ValueError) as error:
                        message = str(error)[:300]
                        stream.failed_batches += 1
                        stream.consecutive_failures += 1
                        stream.failed.update({item: message for item in ids})
                        if stream.consecutive_failures >= BREAKER_FAILURES:
                            stream.suspended = message
                            log(
                                f"Disk tiering: {stream.name} collection suspended for this "
                                f"run after {BREAKER_FAILURES} consecutive failed calls: {message}"
                            )
                        continue
                    stream.consecutive_failures = 0
                    stream.failed.update(outcome.failed)
                    stream.warnings.extend(outcome.warnings[:3])
                    rows.extend(outcome.rows)
                    if outcome.succeeded:
                        windows.append((list(outcome.succeeded), batch.start, batch.end))
                    for target in outcome.succeeded:
                        empty = target in outcome.empty
                        (stream.empty if empty else stream.covered).add(target)
                        checkpoints.append(
                            (
                                target,
                                stream.stream,
                                batch.end,
                                "no_data" if empty else "covered",
                                "No platform metric data in the window." if empty else "Collected.",
                            )
                        )
                if progress["truncated"]:
                    break
            progress["rows"] += store.store_round(
                database,
                run_id=run_id,
                ingested_at=now,
                io_rows=io_rows,
                io_windows=io_windows,
                lun_rows=lun_rows,
                lun_windows=lun_windows,
                checkpoints=checkpoints,
            )
            if progress["truncated"]:
                break

    checkpoints_after = store.load_checkpoints(database, store.IO_STREAM)
    pending = sum(
        1
        for disk in inventory
        if checkpoints_after.get(disk["diskId"]) is None
        or to_utc(checkpoints_after[disk["diskId"]]) < end
    )
    pruned = store.prune_rollups(database, cutoff=end - timedelta(days=config.retention_days))

    window_start = end - timedelta(days=thresholds.window_days)
    statistics = store.window_statistics(database, start=window_start, end=end)
    if inventory and io.batches and not io.covered and not statistics:
        first_error = next(iter(io.failed.values()), "no disk returned platform metric data")
        raise RuntimeError(
            "Azure Monitor returned no disk metrics for the window, so no assessment "
            f"was recorded; first error: {first_error}"
        )

    prices = DiskPriceBook(
        store.load_price_rows(database),
        hours_per_month=thresholds.hours_per_month,
        today=now.date(),
    )
    records = [
        evaluate(
            build_record(
                disk,
                statistics.get(disk["diskId"]),
                prices,
                window_start=window_start,
                window_end=end,
                window_days=thresholds.window_days,
                hours_per_month=thresholds.hours_per_month,
            ),
            thresholds,
        )
        for disk in inventory
    ]
    summary = summarize(records)
    priced = sum(1 for record in records if not record.get("priceMissing"))

    attempted = io.batches + lun.batches
    failed_batches = io.failed_batches + lun.failed_batches
    partial = bool(
        io.suspended
        or lun.suspended
        or (attempted and failed_batches > PARTIAL_FAILURE_RATIO * attempted)
    )
    headline = summary["headline"]
    currency = prices.currency or "USD"
    message = (
        f"Assessed {len(records):,} Premium SSD disks over {thresholds.window_days} days: "
        f"{headline['switchNow']['annualSavings']:,.0f} {currency}/year switch now, "
        f"{headline['potential']['annualSavings']:,.0f} {currency}/year in total. "
        f"{metrics.calls:,} metric calls stored {progress['rows']:,} hourly rows."
    )
    if pending:
        message += f" {pending:,} disks are still catching up to the latest hour."
    if progress["truncated"]:
        message += " The per-run collection budget was reached; the next run continues."
    if prices.status != "ok":
        message += f" Price book {prices.status}: no savings claimed."
    if partial:
        message += (
            f" PARTIAL: {failed_batches:,} of {attempted:,} metric batches failed"
            + (f"; first error: {next(iter(io.failed.values()), '') or next(iter(lun.failed.values()), '')}" if failed_batches else "")
            + "."
        )
    collection = {
        "calls": metrics.calls,
        "rowsWritten": progress["rows"],
        "truncated": progress["truncated"],
        "pendingDisks": pending,
        "vmTargets": len(vm_targets),
        "io": io.summary(),
        "lun": lun.summary(),
        "pruned": pruned,
        "priceBook": prices.diagnostics(),
        "config": asdict(config),
    }
    run = {
        "runId": run_id,
        "computedAt": now,
        "status": "partial" if partial else "succeeded",
        "windowStart": window_start,
        "windowEnd": end,
        "windowDays": thresholds.window_days,
        "diskCount": len(records),
        "pricedCount": priced,
        "currency": prices.currency,
        "thresholds": thresholds.as_dict(),
        "collection": collection,
        "message": message,
    }
    stored = store.store_assessment_run(database, run=run, records=records)
    return {
        "runId": run_id,
        "status": run["status"],
        "message": message,
        "diskCount": len(records),
        "valuations": stored["valuations"],
        "headline": headline,
        "collection": collection,
    }


def _subscription_labels(database: Any) -> dict[str, str]:
    labels: dict[str, str] = {}
    try:
        with database.connect(read_only=True) as db:
            for subscription_id, name in db.execute(
                """
                SELECT lower(subscription_id), any_value(NULLIF(subscription_name, ''))
                FROM resources_current
                GROUP BY 1
                """
            ).fetchall():
                if name:
                    labels[str(subscription_id)] = str(name)
    except Exception as error:  # noqa: BLE001 - names are presentation only
        logging.getLogger(__name__).debug("Disk tiering subscription labels unavailable: %s", error)
    try:
        labels.update({key: value for key, value in database.subscription_labels().items() if value})
    except Exception as error:  # noqa: BLE001 - names are presentation only
        logging.getLogger(__name__).debug("Disk tiering integration labels unavailable: %s", error)
    return labels


def disk_tiering_sync() -> int:
    """Entry point for App_Data/jobs/triggered/flux-disk-tiering."""
    from filelock import Timeout

    from .config import settings
    from .jobs import (
        EXIT_PARTIAL,
        EXIT_RETRY_NEXT_RUN,
        WRITER_LEASE_BUSY,
        _credential,
        database,
        deployment_guarded,
        writer_lease_busy_message,
    )
    from .operational_store import SingletonLeaseUnavailable

    @deployment_guarded
    def sync() -> int:
        database.init()
        integration = database.integration()
        if not integration["enabled"]:
            print("Azure integration is disabled; disk tiering skipped.")
            return 0
        subscription_ids = [
            str(item["subscriptionId"])
            for item in integration.get("subscriptions", [])
            if item.get("subscriptionId")
        ]
        if not subscription_ids:
            print("No Azure subscriptions are configured; disk tiering skipped.")
            return 0
        try:
            with database.singleton_lease("disk-tiering"):
                telemetry_run = database.start_telemetry_run(store.SOURCE)
                try:
                    result = run_disk_tiering(
                        database,
                        credential=_credential(integration),
                        subscription_ids=subscription_ids,
                        subscription_labels=_subscription_labels(database),
                        management_endpoint=settings.azure_management_endpoint,
                    )
                except WRITER_LEASE_BUSY as error:
                    # Rows already committed by earlier rounds stay; their
                    # checkpoints advanced with them, so the next run
                    # resumes where this one stopped.
                    message = writer_lease_busy_message("Disk tiering", error)
                    database.finish_telemetry_run(telemetry_run, "failed", 0, message[:500])
                    print(message)
                    return EXIT_RETRY_NEXT_RUN
                except Exception as error:  # noqa: BLE001 - recorded, then the job fails
                    database.finish_telemetry_run(telemetry_run, "failed", 0, str(error)[:500])
                    print(f"Disk tiering failed: {error}")
                    return 1
                database.finish_telemetry_run(
                    telemetry_run, "succeeded", result["diskCount"], result["message"][:500]
                )
                print(result["message"])
                return EXIT_PARTIAL if result["status"] == "partial" else 0
        except (SingletonLeaseUnavailable, Timeout):
            print("Disk tiering is already running.")
            return 0

    return sync()
