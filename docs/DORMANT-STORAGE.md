# Dormant storage audit

Implementation: `api/storage_audit.py` (classification, pure), `api/storage_audit_collector.py` (Resource Graph + Azure Monitor), `api/storage_audit_store.py` (DuckDB tables), `api/storage_audit_job.py` (`python -m api.jobs storage-audit`, WebJob `flux-storage-audit`), `api/storage_audit_routes.py` (reader API + export), `frontend/src/components/StorageAuditReport.tsx` (Reports → Dormant storage).

## Why

While costing AVD on 2026-09-20 two storage accounts turned up in the `vdi` resource group of **Contoso Prod**, `vdistdiagexample` and `vdistdiagexample`, holding **20.3 TiB of Windows Azure Diagnostics table data** written between July 2021 and September 2023. No VM referenced them, they had **zero transactions in 14 days**, and they cost **$919 per 30 days — about $11,200 a year**. Nothing in a normal cost review flagged them, and the AVD report had quietly attributed the cost to virtual desktops.

Two lessons shaped this feature:

1. **Capacity hides in the wrong service.** `BlobCapacity` read 0 on both accounts; the data was in **table** storage. An audit that checks blobs only misses it entirely, so every account is measured in all four services (blob, table, queue, file).
2. **Dormant needs positive evidence.** No traffic, *and* nothing referencing it, *and* capacity actually measured. Where the evidence is incomplete the verdict is `suspect`, and the row names what is missing. Absence of a tag proves nothing.

## What it classifies

| Class | Dormant when | The trap it avoids |
|---|---|---|
| Storage accounts | No transactions in 14 days, nothing references it, capacity measured in all four services | Data in tables while blobs read zero; **premium** accounts report transactions per service, so an account-scope zero is silence, not idleness (`transactions_measurable`) |
| Unattached disks | Unattached, and for a Site Recovery seed or replica disk, no VM matching its source name exists | ASR seed and replica disks are unattached **by design**. Azure writes `asrseeddisk-<vm8>-<vm8>-<guid>`, truncating the VM name to 8 characters and swapping hyphens for underscores — matching literally reported 337 orphans in an estate that had 18 |
| Disk snapshots | Older than 30 days and the disk (or snapshot) it was taken from no longer exists | An old snapshot of a disk that still exists may be a deliberate restore point, so after 90 days it is `suspect`, not dormant. Snapshots in `AzureBackupRG_*`, named `AzureBackup_*` or tagged by Azure Backup are `live`: the backup policy expires them. An unread disk list, an unknown creation time or an import from a VHD is `suspect` |
| Restore point collections | Its VM no longer exists and Azure Backup did not create it | An Azure Backup collection whose VM is gone may be data retained on purpose after "stop protection, retain data", so it is `suspect` and says to check the vault |
| Recovery Services vaults | No protected items | A vault with items that are all stale is `suspect`, not dormant: the sources may have been deleted, which is worth knowing but is not proof |
| Log Analytics workspaces | No ingestion in the window; retention beyond 31 days is called out separately | — |

Verdicts are `dormant`, `suspect` and `live`. `live` rows are stored too, with the reason, so a later audit does not re-open a resource someone has already cleared.

## How it runs

`flux-storage-audit`, weekly at 05:00 UTC Monday (`0 0 5 * * 1`): dormancy is a slow signal and the audit reads metrics for every storage account in the estate. By hand: `python -m api.jobs storage-audit`.

- **Inventory** from Resource Graph, one single-line query per class. A multi-line query string is truncated by some clients and `summarize` does not always survive, so the job aggregates locally.
- **Metrics** from the regional `metrics:getBatch` endpoint, 50 resources per call, the same path `disk_tiering_collector` uses. Capacity is read over 48 hours (the metric publishes daily) and transactions over 14 days.
- **Cost** from Flux's own `daily_cost_history`, never Cost Management: the latter throttles hard while the cost-history job holds the quota, and returns nothing for the CSP subscriptions (**Contoso Prod**, **Contoso Test**).
- **Read-only.** The job classifies and records. It never deletes, never empties a vault and never changes retention. Every row is a proposal for a person.

## Reading it

`GET /api/reports/storage-audit` (Flux.Reader) returns the newest run, its summary and every finding with evidence; `?status=dormant|suspect|live` filters. `GET /api/reports/storage-audit/export?format=csv|xlsx` is the same rows through the governed export, so the workbook carries the Metadata sheet (generation time, snapshot version, filters). The page is **Reports → Dormant storage**.

## Limitations

- Container, table and share **names** need a data-plane key, so provenance patterns (`WADMetrics*`, `bootdiagnostics-*`, `insights-*`, `azure-webjobs-*`) are matched only when a caller supplies names. The workbook says when a name-level check is still outstanding.
- Transactions are read at account scope. For premium accounts that reports nothing, and the classifier treats the silence as missing evidence rather than idleness.
- Snapshot and restore point collection verdicts read the source disk or VM from Resource Graph; they do not read the backup policy itself, so Azure Backup ownership is recognised by its resource group, name and tags.
- A resource with no cost row (a CSP subscription mid-window, or a resource created after the last billed day) shows a blank cost, not zero.
