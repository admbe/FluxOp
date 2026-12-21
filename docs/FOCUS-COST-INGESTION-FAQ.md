# FOCUS & Cost Ingestion FAQ

**Scope:** How cost data reaches Flux — the four ingestion paths (A Query API / B Cost Details / C FOCUS Blob / D local replay), throttling, and what coverage looks like for a subscription with or without a FOCUS export.
**Canonical sources:** `docs/FOCUS-COST-INGESTION.md` (method + two-plane diagram), `docs/AZURE-COST-MANAGEMENT-THROTTLING.md` (quotas, ledger, alerts), `scripts/provision_focus_exports.ps1` + `provision_focus_export_identity.ps1` (identity), `api/cost.py` + `api/cost_details.py` + `api/jobs.py` + `api/focus.py`.
**Status:** Implemented (Query + Cost Details gated on the quota ledger; Export execution = Azure-scheduled daily; `flux-focus-cost` ingestion = every 6h). The FAQ below is the user-facing complement to the throttling spec's *Observability and alerting* section.

---

## 1. Where does cost start, before Flux touches it?

1. A VM / disk / SQL / Fabric capacity runs in a subscription.
2. Azure meters it hourly (meterId, unit, region, sku).
3. **Azure Cost Management** aggregates that meter into two ledgers:
   - cost by day / resource / service (Query API's `ActualCost` + `AmortizedCost`);
   - normalized `BilledCost` / `EffectiveCost` / `ContractedCost` / `ListCost` per charge (FOCUS).
4. Microsoft refreshes those ledgers **~every 4 hours**. Pulling the same window more often re-reads the same data (`docs/AZURE-COST-MANAGEMENT-THROTTLING.md` § Cache and idempotency rules).

Flux never creates cost — it only *reads*.

## 2. What starts the FOCUS export — and what does Flux own?

**Azure starts the FOCUS export. Flux only provisions it once.**

- One-time provision: `scripts/provision_focus_exports.ps1` runs `az rest PUT https://management.azure.com/subscriptions/<id>/providers/Microsoft.CostManagement/exports/focus-daily?api-version=2025-03-01` per subscription with:
  `type FocusCost`, `timeframe MonthToDate`, `granularity Daily`, `format Csv`, `partitionData=true`, `dataOverwriteBehavior OverwritePreviousReport`.
- Schedule: `schedule.recurrence=Daily`, `status=Active`, a recurrence period starting on the provisioning date, `location` from the storage account.
- Delivery: `type AzureBlob` → the storage account named by `FLUX_FOCUS_STORAGE_ACCOUNT_URL`, container `cost-management`, `rootFolderPath focus/<label>` — **Cost Management's own first-party service principal** writes the Csv + `manifest.json`, not a Flux identity.
- Identities:
  - Provisioning: `scripts/provision_focus_export_identity.ps1` creates a non-interactive provisioning identity with `Cost Management Contributor` on each target subscription and `Storage Blob Data Contributor` on the export storage account. A CI workflow (for example `.gitea/workflows/focus-exports.yml`) can run the provisioning script on a schedule under that identity.
  - Runtime: ingestion uses the App Service **managed identity** with `Storage Blob Data Reader` on that account to *read* the Blob.

After provisioning, Azure runs the export daily — Flux never re-triggers it. `scripts/one-time-exports.ps1` clones this shape for a one-off export.

## 3. Where does it export *from*?

One `focus-daily` export per **source subscription scope** `/subscriptions/<id>`:

- The subscription list lives in `provision_focus_exports.ps1` `$subscriptions` (label → subscription id). The label becomes the Blob folder `focus/<label>`.
- An export created by hand before a subscription joined the map can keep its own name (for example `focus-daily-<label>`); the script looks for existing exports before creating one.
- Some subscriptions cannot have a FOCUS export and stay Query-only: a subscription whose agreement type does not support `FocusCost` (Azure rejects the export, e.g. "not supported for Agreement Type: WebDirect"), or one where the provisioning identity is denied (401/403, deny assignment).
- Re-running the provision script is idempotent — `SKIP` if export exists, `CREATE` if not.

## 4. The 4 ingestion paths (Query, Cost Details, FOCUS, local)

### Truck A — Cost Management Query API (`api/cost.py` — the daily workhorse)

- **Triggered by:** WebJob `flux-cost-history` (daily cost history collection) + `flux-cost` (short freshness check). Schedule-driven, not Azure push.
- **What it sends:** `POST /subscriptions/<id>/providers/Microsoft.CostManagement/query?api-version=2025-03-01`
  `{ type: ActualCost|AmortizedCost, timeframe: Custom, timePeriod: {from,to}, dataset: {granularity: Daily, aggregation: {totalCost: Sum}, grouping: [ResourceId] } }`
  in **14-day chunks** (`cost_history_chunk_days=14`).
- **Throttling gate (from `AZURE-COST-MANAGEMENT-THROTTLING.md`):**
  - Checks `throttle_state.next_allowed_at` + rolling `cost_management_quota_state` (Flux operating ceilings **6/10s, 30/min, 300/hour** = 50% of Microsoft's published **12/60/600** tenant QPU).
  - Estimates `QPU ≈ months in range` (Microsoft notes date-range + factors change cost — header `x-ms-ratelimit-microsoft.costmanagement-qpu-consumed` is authoritative, reconciled after `200`).
  - Enforces `20s × QPU` minimum + tenant-wide **single active request** (`SharedRequestGate` `cost-management` slot) + header-driven backoff (`-retry-after`, `Retry-After` respected verbatim, never shortened).
  - On `429/503` persists the exact server retry duration + `next_allowed_at`, re-queues scope with fair rotation (head-of-queue never blocks 24h). On `401/403` fail-fast, no retry.
- **Where it lands:** operational `cost_history_runs / cost_history_scope_runs / cost_history_request_attempts` (checkpoints) → analytical `daily_cost_history` → snapshot `analytics_publications` → web reads (`FLUX_ANALYTICS_SNAPSHOT_MODE=snapshot` for immutable snapshots, `direct` to read the analytical file directly, typical for a single-host dev setup).

### Truck B — Cost Details API (`api/cost_details.py` — the recovery van)

- Used only when Query fails for a scope or a single subscription-month needs repair.
- Async: `POST .../generateCostDetailsReport` (max 1-month, 13-month lookback) → poll `GET .../getOperationResults` until `Succeeded` → download blob. Respects `x-ms-ratelimit-microsoft.consumption-retry-after` + `Retry-After`. Capped at **4 reports per run** (`cost_details_max_reports_per_run=4`, `cost_history_refresh_days=14` freshness guard).
- Shares the same tenant ledger and writes the same `daily_cost_history` — a newer Cost Details row for the same day atomically supersedes a Query row.

### Truck C — FOCUS Blob (`api/focus.py` + `api/jobs.py focus-cost` — governed history)

- **Every 6 hours** `flux-focus-cost` (singleton lease) lists `BlobServiceClient.list_blobs` on `cost-management/focus/<label>/*manifest.json`, downloads only new `runId` (`manifest.json` + `charge/*.csv`).
- Validates `type FocusCost` + `runId/startDate/endDate`, normalizes (`BilledCost→actual`, `EffectiveCost→amortized`, upper currency, canonical service), upserts in **one writer-lease tx** (`focus_export_manifests` + `focus_cost_charges` keeping full source JSON per charge) → refreshes `focus_cost_current` (winning manifest per `(subscription, billing period)` — **idempotency key = `manifest.runId + period`**) → re-derives `daily_cost_history`.
- **Precedence:** a period covered by FOCUS is authoritative — a later Query refresh for the same day **never overwrites** it (prevents double-count). `focus_import_runs` lives on the **operational plane** (Postgres when `FLUX_OPERATIONAL_DATABASE_ENABLED=true`), so analytical snapshot restores never lose the ingest outcome. **Auth:** managed identity with `Storage Blob Data Reader` on the export storage account only.

### Truck D — Local replay (same transaction, no Blob)

```bash
export FLUX_FOCUS_LOCAL_PATH=/tmp/my-downloaded/focus
python -m api.jobs focus-cost
```

Same validation + DB transaction as the Blob path; source is the local folder. `in/cost-management/` is gitignored. Runs already imported (same `runId`) are skipped.

## 5. Where all the trucks meet

```
Azure meters → Azure Cost Management (Query + Cost Details) + FOCUS Blob (daily Csv)
       ↓ 14d chunks with 429/503 backoff            ↓ every-6h copy
 operational: cost_history_* + throttle_state        operational: focus_import_runs
       ↘                                    ↙
          daily_cost_history (analytical DuckDB — resource/service/date aggregates)
                         ↓
              analytics snapshot → web snapshot (read-only)
                         ↓
 /api/reports/fiscal-outlook (FY) + overview MTD + cost-reconciliation + anomalies + optimizer + virtual tags + Rill + Ask Flux
 (Ask Flux tools get_focus_cost / investigate_cost_change read focus_cost_current + lineage; missing CSP contracted/list fields are returned unavailable, never inferred — FOCUS-COST-INGESTION.md)
```

## 6. Throttling, queues, and fairness (why `429` stops re-reading the same sub)

See the full policy in `AZURE-COST-MANAGEMENT-THROTTLING.md`. Summary here:

- One **tenant-wide permit ledger** keyed by tenant (`cost_management_quota_state` + `throttle_state` on the operational plane); Query, Cost Details, and (when Flux automates it) Export execution contend for the same budget.
- Rolling reservations (10s/60s/1h) + server `retry-after` → `next_allowed_at` are persisted header-driven, never shortened.
- Work priorities: current-period coverage repair → scheduled Export ingestion → freshness checks → historical backfill → Cost Details fallback → ad-hoc sync (ad-hoc queued behind background budget, not bypassing).
- Idempotency: don't re-query the same scope/type/window inside its freshness period; complete historical invoice periods cached; current period at most once per day unless explicit refresh.

## 7. How to check it

There is no `/api/integrations/focus/status` route. Unknown `/api/*` paths can be answered by the SPA catch-all with `200` HTML, so a `200` alone does not prove a route exists — check that the response is JSON.

| Question | Where to look | What you see | Reference |
|---|---|---|---|
| **Is Azure creating the file?** | Azure portal → Cost Management → Exports → `focus-daily` per subscription | `Type FocusCost`, `Frequency Daily`, `Destination cost-management / focus/<label>` `Active`, Last run status | `provision_focus_exports.ps1` § export creation |
| **Is Flux copying the file?** | `GET /api/overview` → `sourceFreshness` (`FocusCost`); `GET /api/operations/pipeline` (admin); the `flux-focus-cost` WebJob history in the App Service Kudu console | `focus_import_runs` outcome (`success`), `manifest_count`, `error` (429 vs 401/403 role hint), freshness age | `FOCUS-COST-INGESTION.md` § Configuration; `api/operational_store.py` |
| **What cost came out?** | `GET /api/reports/focus-cost?startDate=…&endDate=…` (+ optional `&subscriptionId=<id>`) and `GET /api/reports/focus-analytics` (both auth-guarded) | Charge rows + manifest lineage (`runId`, `period`, currency `billing_currency`), reconciled `billed/effective` totals per `focus_export_manifests`; `GET /api/health` shows `analyticsReadMode` + `commit` | `api/main.py` |
| **Local replay** | `FLUX_FOCUS_LOCAL_PATH=/tmp/focus python -m api.jobs focus-cost` | Same validation/transaction as Blob ingest | `FOCUS-COST-INGESTION.md` § Local verification and backfill |

See the throttling doc's **Observability and alerting** for the signals and alerts:

> *Request count by endpoint/tenant/subscription/client type; estimated QPU vs `qpu-consumed`; `qpu-remaining` per window; 429 count + causing header; 503 + `Retry-After`; tenant cooldown + `next_allowed_at`; queue depth + oldest scope; coverage by subscription/month; time since last refresh; Cost Details / Export age.*
> Alert on `3 consecutive 429s`, `cooldown >15m`, `deferred >24h`, `coverage < target`, `actual >> estimated`, `same scope repeatedly fails while others healthy`.

## 8. What happens to a subscription without a FOCUS export?

- **It is still covered for daily cost.** Truck A (Query API, 14-day chunks) fills `daily_cost_history` with `ActualCost` and `AmortizedCost`, so month-to-date totals, the overview and `cost-reconciliation` include the subscription. Removing FOCUS loses charge-level precision (`EffectiveCost`, pricing and commitment fields, contracted/list prices), not the subscription.
- **Charge-level features show it as not covered.** `focus-cost` returns no charges for it, ESR and the savings measures leave it out of their like-for-like set, and Ask Flux states that the subscription is on Query fallback rather than inferring FOCUS fields.
- **Fiscal-year forecasting depends on monthly history, not on FOCUS.** `GET /api/reports/fiscal-outlook` reports `subscriptionCoverage`; a subscription without monthly history is listed as `no_monthly_history`, and with `coverageState: collection_failed` when its last collection attempt failed. A 12-month monthly Query costs about 12 QPU, so it is the request most likely to meet a tenant `429`; the smaller daily chunks often succeed for the same subscription. Turning FOCUS on or off does not change this. The repair is a monthly backfill retry once the cooldown has passed, after which `historyMonths >= 1` for the subscription and the forecast band narrows.
- **Actual and amortized history can start on different days.** Each cost type is collected and checkpointed separately, so `DailyAmortizedCost` may begin later than `DailyActualCost` until the amortized backfill catches up.

## 9. Operational notes

- `version.json` + `frontend/dist/version.json` are stamped at deploy time → `settings.build_commit` → `GET /api/health` `commit` + `GET /api/session` `build` → Shell header chip `v<version> · commit`. Ports: dev Flux `8765` (`FLUX_PORT`), Rill `8786`; production binds `FLUX_HOST`/`FLUX_PORT` from app settings.
- **`throttle_state` / `cost_history_*` / `cost_history_request_attempts`** = operational (PostgreSQL when `FLUX_OPERATIONAL_DATABASE_ENABLED=true`); **`daily_cost_history`** = analytical snapshot — **web reads the last approved snapshot**.

## 10. References

- `docs/FOCUS-COST-INGESTION.md`
- `docs/AZURE-COST-MANAGEMENT-THROTTLING.md`
- `scripts/provision_focus_exports.ps1` · `scripts/provision_focus_export_identity.ps1`
- `FLUX-INTELLIGENCE.md` · `COMMITMENT-OPTIMIZER.md` · `api/operational_store.py`
- Microsoft QPU / retry headers (`x-ms-ratelimit-microsoft.costmanagement-qpu-*`, `Retry-After`) as documented in the throttling doc § *Microsoft-published limits and behavior*.
