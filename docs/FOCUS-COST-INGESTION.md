# FOCUS cost ingestion

Method: FOCUS v1.0 charge-level ingestion (`api/focus.py` + `api/jobs.py` focus-cost)
Source precedence: FOCUS billed/effective/contracted/list → daily ledger → commitment optimizer hourly cube

## Purpose

Flux ingests Microsoft Cost Management FOCUS v1.0 exports as the governed
charge-level cost source. This complements the Cost Management Query API:

- FOCUS retains purchase and usage charges with resource, service, SKU, meter,
  pricing, commitment, tag, and source-lineage fields.
- `BilledCost` is promoted to daily `ActualCost`.
- `EffectiveCost` is promoted to daily `AmortizedCost`.
- `ContractedCost` and `ListCost` are retained per charge for commitment and price-sheet reconciliation.
- Query API data continues to cover subscriptions without a successful export.
- A successful FOCUS period has precedence, so a later Query API refresh cannot
  overwrite or double-count that period (manifest `runId` + period identity is the idempotency key).

Cost anomaly detection, fiscal forecasting, commitment optimization, virtual-tag
showback, and Flux Intelligence all read the same FOCUS-derived evidence — the
ingestion contract below is therefore load-bearing for every FinOps surface.

## Configuration

| Setting | Environment variable | Default |
|---|---|---|
| Enable ingestion | `FLUX_FOCUS_COST_ENABLED` | `true` |
| Show FOCUS as a required source before any data exists | `FLUX_FOCUS_COST_REQUIRED` | `false` |
| Storage account URL | `FLUX_FOCUS_STORAGE_ACCOUNT_URL` | set to the account the exports write to |
| Container | `FLUX_FOCUS_STORAGE_CONTAINER` | `cost-management` |
| Prefix | `FLUX_FOCUS_STORAGE_PREFIX` | `focus/` |
| Manifests imported per run | `FLUX_FOCUS_MAX_MANIFESTS_PER_RUN` | `16` |
| Local source folder (replaces Blob discovery) | `FLUX_FOCUS_LOCAL_PATH` | unset |

| Aspect | Behaviour |
|---|---|
| Authentication | The App Service managed identity (or the identity the Azure SDK credential chain resolves) reads the Blob |
| Required role | Storage Blob Data Reader at the storage-account or container scope |
| Schedule | Every six hours (WebJob `flux-focus-cost`, `0 0 */6 * * *`, singleton) |
| API shape | `BlobServiceClient.list_blobs` + download; `focus_error_message()` maps 401/403 → actionable role hint |

With `FLUX_FOCUS_COST_REQUIRED=false`, the `FocusCost` source stays hidden from
source freshness until the first FOCUS data lands, so a deployment without
exports does not carry a never-synced row.

The worker only lists manifests (`*manifest.json`) and downloads previously ungoverned runs.
Microsoft Cost Management remains responsible for the daily export schedule; the
exports themselves are created once with `scripts/provision_focus_exports.ps1`
(see FOCUS-COST-INGESTION-FAQ.md §2–3).
`FLUX_FOCUS_LOCAL_PATH` overrides Blob discovery for local verification/backfill — same
validation and transactional semantics in both paths.

## Two-plane storage model

```
Operational plane (PostgreSQL when FLUX_OPERATIONAL_DATABASE_ENABLED=true,
                  otherwise operational DuckDB file)
  └── focus_import_runs         — one row per worker invocation (outcome, manifest_count, error)

Analytical plane (DuckDB — mutable file on writer, immutable snapshots on web)
  ├── focus_export_manifests    — export identity, period, lineage, coverage, row/byte counts,
  │                              currency (billing_currency), reconciled billed/effective totals
  ├── focus_cost_charges        — normalized analytical fields + complete source row as JSON
  │                              (future schema evolution without re-ingestion)
  ├── focus_cost_current        — current imported manifest per (subscription, billing period)
  │                              — VIEW over charges; commitment optimizer reads only here
  └── daily_cost_history        — resource/service/currency/date aggregates derived from
                                 focus_cost_current + Query API fallback; consumed by:
                                 cost-summary reports, cost-anomaly engine, fiscal forecasts,
                                 evidence packs, virtual-tag showback, Rill, and Ask Flux
```

```mermaid
flowchart LR
    Blob[("FOCUS Blob\ncost-management/focus/")] --> Worker["flux-focus-cost worker\n(singleton lease)"]
    Worker --> Op[("Operational plane\nfocus_import_runs")]
    Worker -->|idempotent upsert| Anal[("Analytical plane\nfocus_export_manifests\nfocus_cost_charges\nfocus_cost_current")]
    Anal --> Daily[("daily_cost_history")]
    Daily --> Reports["Reports · Anomalies · Forecasts\nCommitment optimizer · Virtual tags\nAsk Flux tools"]
    Anal --> Snapshot{{"Analytics snapshot\npublication → web read-only"}}
    Snapshot --> Web["API /api/reports/*\n/api/intelligence/chat"]
```

Manifest path + `runId` + `(subscription, period)` make imports idempotent. A newer
manifest for the same subscription and period atomically supersedes the previous run;
`focus_cost_current` always reflects the winning manifest. Re-downloaded runs with the
same `runId` are no-ops in the same transaction.

### Why two planes matter here

- `focus_import_runs` is durable coordination state (attempt, retry, health) and lives
  alongside `cost_history_runs`, `throttle_state`, and `analytics_publications` on the
  operational plane so a restored analytical snapshot never replays or loses a worker outcome.
- `focus_cost_charges` is columnar evidence and stays on the analytical plane where
  DuckDB powers cost-summary, FOCUS investigation, and hourly commitment simulation queries.
- Web requests read FOCUS evidence from immutable snapshots (`FLUX_ANALYTICS_SNAPSHOT_MODE=snapshot`);
  the writer alone holds the DuckDB lease. A long report query never blocks ingestion.

## Focus → daily ledger derivation

1. Validate manifest (type `FocusCost`, has `runId`/`startDate`/`endDate`, has blobs).
2. Download charge files, parse, normalize (canonical service names, currency upper-casing,
   `BilledCost`→actual / `EffectiveCost`→amortized mapping).
3. Insert into `focus_export_manifests` + `focus_cost_charges` within one writer-lease transaction.
4. Refresh derived views/tables (`focus_cost_current`, `daily_cost_history`) — superseded
   periods are removed atomically.
5. Record outcome in `focus_import_runs` (operational plane) with manifest count and error if any.
6. Publish analytics snapshot (`analytics_publications`) so web readers see the new charges
   without opening the mutable file.

Currency is selected before aggregation (majority-currency rule) — the ingested grain
preserves per-charge currency but downstream reports never sum mixed currencies.

## Local verification and backfill

Set `FLUX_FOCUS_LOCAL_PATH` to the root containing downloaded export folders,
then run:

```powershell
python -m api.jobs focus-cost
```

Local and Azure Blob imports use the same validation and database transaction.
Source files are never committed; `in/cost-management/` is ignored.
The command takes no further arguments. A manifest whose `runId` is already
imported is skipped; a newer run for the same subscription and period supersedes it.

Check health:

```
GET /api/overview                         — sourceFreshness, including the FocusCost source
GET /api/operations/pipeline              — queue, publication and throttle state (admin)
GET /api/reports/focus-analytics          — export coverage, version, and freshness lineage
GET /api/reports/focus-cost?startDate=…   — charge-level evidence with manifest lineage
GET /api/health                           — analyticsReadMode, last snapshot version
```

`/api/reports/focus-cost` also accepts `endDate`, `currency`, `subscriptionId`,
`serviceName`, `resourceId`, `chargeCategory`, `pricingCategory` and
`commitmentDiscountType`.

### Verifying a deployment

1. Each subscription with an export shows `focus-daily` as Active in Cost Management → Exports, with a successful last run.
2. Manifests and charge files appear under `<container>/<prefix><label>/` in the storage account.
3. The latest `flux-focus-cost` run in `focus_import_runs` has outcome `success` and a non-zero `manifest_count`; a 401/403 error names the missing role.
4. `GET /api/reports/focus-analytics` lists the expected subscriptions and billing periods.
5. `GET /api/reports/focus-cost` for a covered period returns charges with manifest lineage, and its billed/effective totals match `focus_export_manifests`.

## Cost anomaly connection

`daily_cost_history` populated from FOCUS is the input to the seasonal anomaly engine
(`api/cost_anomaly.py`, method `cost-seasonal-mad-v1`). Gaps such as a missing
subscription day are collection gaps (not zero-usage) and are verified against the
subscription's ledger dates before scoring. An incomplete FOCUS backfill therefore
directly affects anomaly maturity and is visible as `warming_up` rather than `normal`.

## Ask Flux connection

Ask Flux tools `get_focus_cost` and `investigate_cost_change` read only
`focus_cost_current` + manifests. Every answer that cites FOCUS lists its manifest
lineage and explicit coverage (which subscriptions/periods have FOCUS vs. Query fallback).
Missing CSP contracted/list fields are returned as unavailable, never inferred as savings.

## Last-month cost fields

The resource-level `*LastMonthCost` fields (opportunities, fleet telemetry,
inventory, unit economics; "Field renames 2026-09" in `docs/architecture.md`)
are summed from `daily_cost_history` for the calendar month before the latest
billed day in `costs_current`. They are `null` unless that month is fully
covered for the resource's subscription and cost type: a row-bearing
`usage_date` for every day of the month, whether the rows came from the FOCUS
ledger derivation above or from the Query-API fallback. A collection gap
therefore surfaces as "not fully covered" rather than as a cheaper month, the
same way it surfaces as `warming_up` for anomalies. Month-to-date (`*M2DCost`)
fields stay on `costs_current` and are unaffected by FOCUS coverage.

## Effective savings rate (ESR)

One definition, in `api/savings_rate.py`, backs the analytics canvas tile
(semantic measure `focus_cost.effective_savings_rate`), the geography report
(`esr`), and the Reports tab's realized discount (`discountPercent`):

```text
ESR           = 1 - SUM(EffectiveCost) / SUM(ListCost)   over the like-for-like set
like-for-like = ChargeCategory = 'Usage' AND ListCost > 0 AND EffectiveCost > 0
coverage      = like-for-like SUM(EffectiveCost)
                / SUM(EffectiveCost) of usage charges with EffectiveCost > 0
```

- **Same charges on both sides.** ListCost is the on-demand price of a charge,
  so it can only be compared with the effective cost of that same charge.
  Azure writes `ListCost = 0`, not an empty cell, on charges without a
  published list rate (reservation-covered usage, unused commitment hours,
  many CSP lines). "Has a list price" therefore means `> 0`, never
  `IS NOT NULL`. A numerator such as `SUM(list_cost - effective_cost)` that
  relies on NULL to skip unpriced charges would subtract the full effective
  cost of every zero-ListCost row and drive the rate far below -100%.
- **Usage only.** Commitment purchases carry billed and list cost but amortize
  their effective cost onto usage rows. Refunds, credits, adjustments and tax
  have no on-demand counterpart.
- **Amortized basis.** EffectiveCost is compared with ListCost. BilledCost is
  never used, so up-front purchases cannot distort the rate.
- **Coverage is always shown** beside the rate (canvas tile and "List price
  present" health row, geography `pricedShare`, Reports `pricedSharePercent`).
- **Withheld, never clamped.** The rate is `null` when like-for-like list cost
  is under 1 (billing currency), coverage is under 5%, or effective cost
  exceeds 2x list (ESR below -100%). On a like-for-like set, a value that low
  means the two columns are on different bases: currency, unit, or a per-unit
  price beside an extended cost. Paying somewhat above list (0 to -100%) is
  shown as is.
- Unused commitment cost has no list price, so it sits outside realized ESR.
  It surfaces as commitment utilization and waste.
- The commitment optimizer's **contracted ESR** (against negotiated PAYG) and
  **list ESR** (against list) use the same formula, `savings_rate`, on a
  modeled portfolio. See COMMITMENT-OPTIMIZER.md section 10.
- The semantic measures `total_savings` (list minus effective cost, the amount
  behind the rate), `negotiated_discount` (list minus contracted cost) and
  `commitment_discount_savings` (contracted minus effective cost) use the same
  rule and guards through `guarded_savings_sql`: usage charges with both
  compared costs positive, `null` when the baseline is under 1, coverage under
  5%, or the cost exceeds 2x its baseline. An amount is therefore withheld
  exactly when the rate over the same rows is; `total_savings` never shows
  an amount beside a withheld `effective_savings_rate`.

`tests/test_effective_savings_rate.py` covers the like-for-like rule with
synthetic rows that mix priced and zero-ListCost charges.

## Current limitations

- Only subscriptions with configured FOCUS exports have charge-level coverage; others remain
  on Query API daily aggregates.
- CSP `ListCost` is not treated as a savings baseline when the provider supplies
  zero or incomplete values.
- Contracted-price reporting remains unavailable where CSP exports omit usable
  contracted/list price evidence.
- Historical charge rows are re-evaluated through current inventory + current virtual-tag
  rules — point-in-time monthly allocation journals are not yet materialized.
