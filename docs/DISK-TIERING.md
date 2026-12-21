# Disk tiering: Premium SSD to Standard SSD

Flux's native version of the offline "Disk Performance Analysis (Azure Monitor)"
workbook. For every Premium SSD managed disk it measures 30 days of platform
metrics, checks whether the same-size Standard SSD tier would carry the load,
and prices the change from the Flux price sheet net of Standard SSD transaction
charges.

Flux never changes a disk. Every proposal is a draft for the owner to validate.

## Where it shows up

| Surface | What |
|---|---|
| **Reports → Disk tiering** | Headline cards (switch now, review band, ASR decision, unattached), the status × disk group savings matrix, what-if thresholds, a filterable and sortable disk table, and an XLSX export. |
| **Opportunities** | Kind `flux_disk_tier_down` (family `disk_tier_down`, source `flux_intelligence`). Each row carries a governed valuation: `valued_no_confidence`, value source `price_sheet_tier_difference`. |
| **API** (Flux.Reader) | `GET /api/reports/disk-tiering` and `GET /api/reports/disk-tiering/export`. Both accept the optional what-if parameters `strongMax`, `reviewMax`, `latencyMs` and `queueDepth`. |
| **WebJob** | `flux-disk-tiering` runs every 6 hours at 03:45, 09:45, 15:45 and 21:45 UTC (moved off 00/06/12/18:45 on 2026-10-17: `flux-advisor` queues a sync at those times and the sync worker then holds the writer lease for minutes, which made this job exit lease-busy) and publishes an analytical snapshot after a clean run. Its telemetry run source is `azure_monitor_disks` in `/api/telemetry/status`. |

Code:
- `api/disk_tiering.py`: method and price book. Pure, with no I/O.
- `api/disk_tiering_collector.py`: Resource Graph and `metrics:getBatch`.
- `api/disk_tiering_store.py`: DuckDB storage, the opportunity branch, and report assembly.
- `api/disk_tiering_job.py`: job orchestration.
- `api/disk_tiering_export.py`: the workbook.
- `api/disk_tiering_api.py`: the endpoints.
- `frontend/src/components/DiskTieringReport.tsx` and `frontend/src/diskTiering.ts`: the page.

## Method

### Inputs

- **Inventory.** Azure Resource Graph supplies every `Premium_LRS` and `Premium_ZRS` disk: size, performance tier, `diskIOPSReadWrite`, `diskMBpsReadWrite` (these reflect any performance-tier override), `diskState`, bursting and tags. VM storage profiles map each disk to its VM and LUN, or to "OS disk".
- **Metrics.** Azure Monitor platform metrics come through the regional `metrics:getBatch` API. There is no agent. Calls go up to 50 resources per subscription, region and namespace, at `interval=PT5M` and `aggregation=average,maximum`.
  - On the disk (`microsoft.compute/disks`): `Composite Disk Read Operations/sec`, `Composite Disk Write Operations/sec`, `Composite Disk Read Bytes/sec` and `Composite Disk Write Bytes/sec`.
  - On the VM (`microsoft.compute/virtualmachines`): `Data Disk Latency` and `Data Disk Queue Depth`, split with `LUN eq '*'`, plus `OS Disk Latency` and `OS Disk Queue Depth`.
- **Prices.** Consumption rows of `price_sheet_current`, the table behind the semantic `price_sheet` model, each normalised by its unit of measure (`1/Month`, `N Hours`, `10K`).
  - Rows priced at zero are ignored, and so are SAP Special meters. The sheet lists `P40 - SAP Special LRS Disk` and `P50 - SAP Special LRS Disk` at $0.00 in every region; before this was excluded they won the lower-Premium tie and priced every P40 and P50 disk at $0, which turned a real saving into "Keep Premium".
  - A Premium price at or below the Standard price for the same disk is treated as missing, so no saving is claimed and the report lists the disk under its price limitations.

### Statistics (per disk, over the window)

Azure reports the same value for "average" and "maximum" on composite disk metrics at every grain, so an hourly query has no peak. Flux queries 5-minute averages and maxima and stores each hour as its mean (of the 5-minute averages), its peak (the busiest 5-minute maximum) and its sample count. On composite disk metrics the maximum equals the average; VM latency and queue depth report a distinct maximum, as the workbook's spike columns used.

| Column | Definition |
|---|---|
| Avg IOPS / MB/s | Mean of 5-minute averages (hourly means weighted by sample count). |
| P95 IOPS / MB/s | 95th percentile (linear interpolation) of hourly peaks. |
| Max IOPS / MB/s | Busiest 5-minute value in the window. |
| P95 latency / queue | 95th percentile of hourly averages of the LUN's combined read+write value; the same value fills both latency columns. |
| Spike P95 | 95th percentile of the hourly maximums (shown in notes). |
| Samples | Hours with I/O data. |

Throughput is MiB/s (bytes ÷ 1,048,576).

### Status

- **Utilisation.** IOPS utilisation is P95 read IOPS plus P95 write IOPS, divided by provisioned IOPS. Throughput utilisation is P95 read MB/s plus P95 write MB/s, divided by provisioned MB/s.

  | Status | Rule (first match wins) |
  |---|---|
  | No metrics in window | No utilisation could be computed. |
  | Latency / Queue Review | P95 latency > 50 ms, or P95 queue depth > 2. |
  | Strong Candidate | The higher utilisation is ≤ 10%. |
  | Review | The higher utilisation is ≤ 25%. |
  | Keep / Validate | Otherwise. |

- **Missing latency.** A disk without latency passes the guardrail, as in the workbook: disks with no running VM have none. If an attached disk returned I/O but no LUN latency, its notes and the report limitations say so.
- **What-if.** The thresholds are defaults, and what-if values on the page re-sort the stored assessment.

### Proposed tier and saving

- **Proposed tier.** The same-size Standard SSD tier (P*n* → E*n*, LRS → StandardSSD_LRS, ZRS → StandardSSD_ZRS). It is proposed only when P95 total IOPS and MB/s fit that tier's base limits. Bursting is ignored.

  | Tier | IOPS | MB/s |
  |---|---|---|
  | E1–E50 | 500 | 60 |
  | E60 | 2,000 | 400 |
  | E70 | 4,000 | 600 |
  | E80 | 6,000 | 750 |

- **Monthly saving.** Premium list price − Standard list price − estimated transactions.
  - Estimated transactions = (avg read IOPS + avg write IOPS) × 730 h × 3,600 s × regional price per operation.
  - No positive net saving means "Keep Premium".
  - The annual saving is the monthly saving × 12.
- **Performance-tier override.** A disk whose performance tier is set above its size tier is priced at the billed (higher) Premium tier. The Standard tier still follows size.

### Groups

| Group | Rule |
|---|---|
| Attached | `diskState` Attached. |
| Reserved (VM deallocated) | `diskState` Reserved. |
| ASR replica | Not attached or reserved, and the name contains "asr" (the workbook's rule: replicas end `-ASRReplica`, seed disks start `asrseeddisk-`) or the tags mention ASR (Flux Intelligence's extra marker). Change these disks through the ASR replication settings, not on the disk. |
| Unattached | Everything else. Deleting saves the full Premium price. |

### Headline (the workbook's Savings Summary formulas)

- **Switch now** has two parts:
  - Strong Candidate attached disks.
  - Disks on deallocated VMs: Strong Candidate plus No metrics in the Reserved group.
- **Next:** Review band, attached disks.
- **DR decision:** every ASR replica disk.
- **Unattached:** every unattached disk, at switch value.
- **Everything:** all disks that fit and net a saving.

### Opportunities

A disk becomes a `flux_disk_tier_down` opportunity when it has a positive saving and one of these holds:
- It is Attached or Reserved, and Strong Candidate or Review.
- It is Reserved with no metrics in the window.
- It is an ASR replica.

The confidence label is High (Strong Candidate), Medium (Review) or Review (otherwise). Each run replaces the family's valuation rows, so disks that stop qualifying leave the Overview's governed totals.

## Collection and storage

- **Checkpoints.** Each disk (I/O stream) and each VM (LUN stream) keeps a checkpoint in `telemetry_collection_checkpoints` (source `azure_monitor_disks`). A new target backfills 30 days. A known target re-collects from one hour before its checkpoint, in 24-hour windows. A round's rows and the checkpoints they advance commit in one DuckDB transaction.
- **Tables.** None of these has a primary key; idempotency is a windowed delete + insert.
  - `disk_io_hourly`
  - `disk_lun_hourly`
  - `disk_tier_runs`
  - `disk_tier_assessments`
  - `disk_tier_assessments_current` (a view)
- **Retention.** Rollups are kept for 35 days, and that minimum is enforced. The last 20 runs are kept.
- **Writes.** Every write in `api/disk_tiering_store.py` is wrapped in `database.writer_lease()` around one `FluxDatabase.connect()` transaction: once per collection round (after that round's metric calls have returned), once for the retention prune, once for the assessment run and once for its valuation refresh. The lease is waited for up to `FLUX_WRITER_LEASE_WAIT_SECONDS` and is never held across Azure calls, so a run that collects for up to 45 minutes holds it only for its short write bursts. If the lease stays busy the job exits with code 2 (retry next run) and the rows already committed keep their checkpoints. The job runs under a `disk-tiering` singleton lease and the deployment quiesce guard.
- **Budget.** Each run stops at 1,500 metric calls or 45 minutes, then resumes from its checkpoints on the next run. A first backfill of a large estate can take several runs; the report states how many disks are still catching up.
- **No data.** A disk with no data in a window is checkpointed as `no_data`.
- **Failures.**
  - A failed call never advances a checkpoint.
  - Three consecutive failed calls suspend that stream for the run.
  - More than 25% failed batches marks the run partial: exit code 2 and no snapshot publication.
  - If no disk returned metrics and nothing is stored for the window, the run fails without recording an assessment.
- **Heartbeat.** A heartbeat prints every 60 seconds, so Kudu's 120-second idle watchdog never stops a long call.

## Configuration

| Setting | Default | Meaning |
|---|---|---|
| `FLUX_DISK_TIER_STRONG_MAX_UTILIZATION` | `0.10` | Strong Candidate upper bound. |
| `FLUX_DISK_TIER_REVIEW_MAX_UTILIZATION` | `0.25` | Review upper bound. |
| `FLUX_DISK_TIER_LATENCY_REVIEW_MS` | `50` | P95 latency guardrail. |
| `FLUX_DISK_TIER_QUEUE_REVIEW_DEPTH` | `2` | P95 queue depth guardrail. |
| `FLUX_DISK_TIER_WINDOW_DAYS` | `30` | Assessment window (capped at retention). |
| `FLUX_DISK_TIER_HOURS_PER_MONTH` | `730` | Transaction estimate basis. |
| `FLUX_DISK_TIER_BACKFILL_DAYS` | `30` | First collection for a new disk or VM. |
| `FLUX_DISK_TIER_RETENTION_DAYS` | `35` | Rollup retention (minimum 35). |
| `FLUX_DISK_TIER_MAX_WINDOW_HOURS` | `24` | Hours per `getBatch` call (1–72). |
| `FLUX_DISK_TIER_MAX_CALLS` | `1500` | Metric calls per run. |
| `FLUX_DISK_TIER_MAX_SECONDS` | `2700` | Collection time per run. |
| `FLUX_DISK_TIER_LAG_MINUTES` | `20` | Only hours older than this are collected. |
| `FLUX_DISK_TIER_OVERLAP_HOURS` | `1` | Hours re-collected before a checkpoint. |

An invalid threshold set (for example strong > review) falls back to the defaults as a whole.

## Permissions

The job uses the Flux Azure integration's credential: the App Service managed identity (`FLUX_MANAGED_IDENTITY_CLIENT_ID`) in production. It needs:

- **Monitoring Reader** on every subscription that holds Premium disks or their VMs. `metrics:getBatch` needs `Microsoft.Insights/metrics/read` on both the disks and the VMs, requested with the `https://metrics.monitor.azure.com/.default` scope. A 403 here makes every call fail, and the run then records no assessment.
- **Read access for Resource Graph** on the same subscriptions. This is assumed to be in place already: inventory sync uses it, and Monitoring Reader grants `*/read` as well.
- **The price sheet import** (`flux-price-sheet`), already configured for the commitment optimizer. Without managed-disk rows no saving is claimed.

Assumed, not verified here: the managed identity already has Reader on the configured subscriptions, and those subscriptions are the only ones assessed. No write permission is needed. Flux does not change disk tiers.

## Differences from the workbook

1. **Storage.** Flux stores hourly rollups (mean, peak, count) instead of raw 5-minute series. Averages, P95 of hourly peaks and max are identical by construction, and the rollups are roughly 12× smaller.
2. **Window.** A rolling 30 days ending at the last complete hour, refreshed every 6 hours, instead of one fixed calendar window.
3. **Throughput unit.** Bytes/sec convert to MiB/s (÷ 1,048,576), the same conversion the scripts that built the workbook used. Not a deviation; stated here because the workbook itself does not say so.
4. **Prices.**
   - The price sheet stores no region column, so the region is read from the product text. Both EA ("US West 3") and retail ("West US 3") names are recognised.
   - Ties resolve conservatively: lower Premium price, higher Standard price.
   - Zero-priced rows and SAP Special meters are never candidates. The workbook's price query excluded SAP meters too; without that exclusion the $0 SAP Special rows won the lower-Premium tie.
   - Mixed currencies fail closed.
   - A ZRS disk with no ZRS price is priced at LRS rates and flagged, as in the workbook.
5. **Export.** It writes values rather than live formulas. What-if thresholds live on the page and carry into the export.
6. **Opportunities exclude some groups.**
   - Unattached disks: the governed `unattached_disk` delete finding already claims the full price, and a second, smaller claim would double count.
   - Keep / Validate and Latency / Queue Review disks.
   - Attached disks with no metrics.

   The page and export still show every disk.
7. **Not reproduced.** The workbook's hard-coded August billing context (focus_cost totals, deleted disks) and its LogicMonitor corroboration sheet. Opportunities show each disk's current month-to-date cost run rate instead.
8. **Replica tags.** A disk without a VM whose tags mention ASR also counts as an ASR replica (Flux Intelligence's marker); the workbook used the name alone.
9. **Missing prices.** The workbook fell back to a default transaction rate for regions without one; Flux claims no saving when the price sheet has no Premium, Standard or transaction price for the disk's region.

## Limits

- Standard SSD bursting is ignored, and transaction charges are uncapped, so the transaction estimate is a floor for busy disks.
- Changing tier needs the VM deallocated (a short outage), is blocked while a SAS export is active, and moves a single-instance VM SLA from 99.9% to 99.5%.
- LUN mapping follows the current VM storage profiles. A disk moved between VMs inside the window is de-duplicated per hour.
- Disks on deallocated VMs and ASR replicas have no metrics; their saving is the tier difference.
- The ASR heuristic can misclassify an unattached disk whose name or tags merely contain "asr".
- Latency and queue depth come from the VM, per LUN, and exist only while the VM runs.

## Production validation checklist

1. **Metric names.** Confirm the metric names return data at `PT5M`: the four `Composite Disk …/sec` metrics on a Premium disk, and `Data Disk Latency` / `Data Disk Queue Depth` (dimension `LUN`), `OS Disk Latency` and `OS Disk Queue Depth` on a running VM. In `disk_tier_runs.collection_json`, check `io.firstErrors`, `lun.firstErrors` and `lun.suspended`.
2. **Permissions.** Grant Monitoring Reader on each subscription, run the job once from Kudu, and check `/api/telemetry/status` for source `azure_monitor_disks`.
3. **Price book.** Check `collection_json.priceBook`: it should read `status` `ok`, with non-zero `diskPrices` and `operationPrices`, and `unresolvedRegions` near 0. Spot-check one region's P*n*/E*n* monthly prices and its Standard SSD operations price per 100M.
4. **Workbook totals.** Once backfill completes (`pendingDisks` 0), compare with the 2026-09-12 workbook:
   - 1,176 disks.
   - About $266K/year where the disk fits Standard SSD limits and nets a saving.
   - About $130K/year switch now.
   - About $109K/year ASR decision.
   - About $2.5K/year unattached.

   Expect movement from the different window, disks created or deleted since, and the MiB/s unit.
5. **Latency coverage.** Latency coverage for attached disks should be high: the report limitation "Latency and queue depth were not returned for N attached disks" should be small.
