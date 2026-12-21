<p align="center">
  <img src="assets/flux-banner.png" alt="Flux Intelligence — governed evidence, analyzed." width="720">
</p>

<h1 align="center">Flux</h1>

<p align="center"><b>Governed evidence, analyzed. — v2.0.0</b></p>

> **Build contract:** `version.json` `{version: "2.0.0", commit, shortCommit, buildId, buildTime, ref}` is stamped by the run that ships, the deploy workflow (step "Stamp build version" → `frontend/dist/version.json` + `version.json` from `GITHUB_SHA`, `shortCommit` truncated to 7), resolved at runtime as `settings.build_commit` (`api/config.py: _resolve_build_commit()`), and surfaced via `GET /api/health` (`commit`), `GET /api/session` (`build: {version, commit}` + `dataCurrency`), and the Shell header chip `<shortCommit>` (click-to-copy) + footer `v2.0.0 · <shortCommit>` (`frontend/src/components/Shell.tsx`).

<p align="center">
  <a href="https://fluxop.ai"><img src="https://img.shields.io/badge/website-fluxop.ai-0f9d8c" alt="fluxop.ai"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3776ab?logo=python&logoColor=white" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/react-19-61dafb?logo=react&logoColor=white" alt="React 19">
  <img src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white" alt="FastAPI">
  <img src="https://img.shields.io/badge/DuckDB-1.4.5-fff000?logo=duckdb&logoColor=black" alt="DuckDB 1.4.5">
  <img src="https://img.shields.io/badge/Azure-Resource%20Graph%20%C2%B7%20Cost%20Management-0078d4?logo=microsoftazure&logoColor=white" alt="Azure">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/FOCUS-v1.0-5b21b6" alt="FOCUS v1.0">
  <img src="https://img.shields.io/badge/FinOps%20Toolkit-v14-5b21b6" alt="Microsoft FinOps Toolkit v14">
  <a href="docs/FLUX-INTELLIGENCE.md"><img src="https://img.shields.io/badge/Ask%20Flux-22%20governed%20tools-0f9d8c" alt="Ask Flux: 22 governed tools"></a>
  <img src="https://img.shields.io/github/last-commit/admbe/FluxOp?color=555" alt="Last commit">
  <img src="https://img.shields.io/github/languages/top/admbe/FluxOp?color=3178c6" alt="Top language">
</p>

<p align="center">
  <a href="https://fluxop.ai">Website</a> ·
  <a href="#product-scope">Product scope</a> ·
  <a href="#flux-intelligence">Flux Intelligence</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="https://doc.fluxop.ai/">Documentation</a> ·
  <a href="#api">API</a>
</p>

---

Flux is a focused Azure inventory and FinOps intelligence workspace.

It synchronizes Azure Resource Graph, Azure Advisor, Cost Management, Azure Monitor, and LogicMonitor coverage over a **two-plane store** — operational state in **PostgreSQL** (`FLUX_OPERATIONAL_DATABASE_ENABLED`, `OperationalStore`, advisory-lock singleton `flux-duckdb-writer`, `FLUX_ANALYTICS_SNAPSHOT_MODE=snapshot` in prod) and analytical state in **DuckDB** (`duckdb==1.4.5` exact-pinned, materialized `resources_current`/… tables, single-writer with `writer.lock` + WAL), bridged by **immutable versioned snapshots** in private Blob storage (`SnapshotPublisher` → `AnalyticsSnapshotManager`). The web (`GET /api/health` `commit` + `GET /api/session` `build`/`dataCurrency`) surfaces header chip `<shortCommit>` + footer `v2.0.0 · <shortCommit>`; dev fallback `FLUX_ANALYTICS_SNAPSHOT_MODE=direct` keeps the lease-guarded path.

## Product scope

The active application contains fifteen areas:

- **Overview** — rich charts for estate shape, regional footprint, actual month-to-date cost (vs the prior period; on the 1st–2nd, the latest finalized month-to-date with its dates), utilization coverage, opportunities, and **savings**: realized savings by month (FOCUS negotiated + commitment discounts with the effective savings rate) and the identified → accepted → implemented → realized pipeline (`GET /api/overview/savings`).
- **Inventory** — searchable Azure Resource Graph inventory enriched with cost and VM performance summaries.
- **Watch** — a VM watchlist with power state and AutoSchedule tag schedules.
- **Virtual Desktop** — Azure Virtual Desktop estate, users, cost, and reporting.
- **Changes** — exact consecutive-snapshot inventory diffs with filterable evidence and warming-up-aware median/MAD change-volume detection.
- **Cost analysis** — an Azure-style, cross-subscription cost analysis workspace.
- **Cost anomalies** — governed seasonal anomaly detection, triage, export, and evidence packs.
- **Reports** — native cost, optimization, disk tiering, SQL, dormant storage, financial planning (forecast, budgets, executive workbook), geography, governance and allocation reporting across nine sections.
- **Explore (Beta)** — two native tabs over the governed semantic layer: **SQL Console · Ask Flux** (validated read-only `POST /api/semantic/sql`, plain language to SQL via `POST /api/semantic/expert`) and the **Command Center** canvas (live tiles from `POST /api/semantic/query`). No iframes.
- **Opportunities** — searchable Azure Advisor recommendations and branded **Flux Signals** findings, with evidence, confidence, actual-cost context, and provenance-aware gross and risk-adjusted value.
- **Right-sizing plan** — planning boards that turn telemetry-backed candidates into reservation and savings-plan purchase decisions, with a decision log.
- **Commitment optimizer** — hourly RI/Savings Plan portfolio simulation with purchase-ready gates, versioned manifests and scenario comparison (`docs/COMMITMENT-OPTIMIZER.md`, `GET /api/commitments/optimizer/*`).
- **[Flux Intelligence](#flux-intelligence)** — **Ask Flux**, the conversational assistant (read-only apart from one admin-gated tool that creates a right-sizing board) that answers from governed evidence rather than raw database access.
- **Estate map** — the knowledge-graph view of the estate (behind `FLUX_KNOWLEDGE_ENABLED`).
- **Administration** — Azure tenant/subscription scope, independent source-run status, telemetry coverage, and AI configuration.

The former scenario studio, ad-hoc file ingestion, generated dashboards, and browser-only persistence are not part of v2.

## Technology

- React 19, TypeScript, and Vite
- Recharts and Lucide
- FastAPI and Pydantic
- DuckDB — **analytical plane only**: append-only snapshots, 8 materialized hot `*_current` tables (`resources_current`, `costs_current`, and the commitment, policy, Advisor, rule, confidence, and valuation sets), immutable versioned snapshots behind `FLUX_ANALYTICS_SNAPSHOT_MODE=snapshot` (`SnapshotPublisher` + `AnalyticsSnapshotManager`); single-writer `duckdb==1.4.5` exact-pinned, `writer.lock` + WAL
- PostgreSQL — **operational plane**: `OperationalStore` (bounded pool 8, `FLUX_OPERATIONAL_DATABASE_ENABLED` in prod, advisory-lock singleton `flux-duckdb-writer`, `analytics_apply_jobs` / `analytics_publications` / staged-payload registry, `throttle_state`, sync claims) — domain mixins `api/virtual_tags_store.py`, `api/cost_history_store.py`, `api/rightsizing_store.py`, `api/telemetry_store.py` behind `FluxDatabase` facade + `api/observability.py` (`FluxJsonFormatter`, `traceId`/`X-Trace-Id`)
- App Service Authentication and Microsoft Entra app roles
- Azure Identity for secretless ARG, Advisor, and Cost Management access
- Local Azure PowerShell identity for development access

See the [published documentation](https://doc.fluxop.ai/) for the customer-facing guides. Repository-level technical references remain available in [docs/architecture.md](docs/architecture.md) and [docs/entra-managed-identity.md](docs/entra-managed-identity.md).

## Build and runtime identity

Flux **`2.0.0`** is baked into `version.json` at deploy time (the deploy workflow's "Stamp build version" step writes `frontend/dist/version.json` + root `version.json` from `GITHUB_SHA` with truncated `shortCommit`). At runtime `api/config.py: _resolve_build_commit()` hydrates `settings.build_commit` and `api/main.py` exposes it; verify with `curl http://127.0.0.1:8765/api/health | jq .commit` (should be the deployed short commit) and the Shell header chip / footer `v2.0.0 · <shortCommit>`.

## Ports, hosts, and databases

| Surface | Port | Binding / host | Where configured |
|---|---|---|---|
| Flux dev | `8765` | `127.0.0.1` by default | `FLUX_PORT`, `frontend/vite.config.ts` proxy target, `start-flux.ps1`, `app.py` |
| Vite dev server | `5173` | `localhost` | `frontend/vite.config.ts` (proxies `/api` to `8765`), `frontend/playwright.config.ts` baseURL |
| Rill dev | `8786` | same host as Flux dev | passed when starting Rill (not in `rill/rill.yaml`); connector `rill/connectors/duckdb.yaml` — read-only explore |
| Flux on App Service | `8000` | `0.0.0.0` inside App Service | deploy-time additive safety-net settings `FLUX_HOST`, `FLUX_PORT`, `WEBSITE_SKIP_RUNNING_KUDUAGENT`, `FLUX_AUTH_MODE` |

The local analytical database is `data/flux.duckdb` (`FLUX_DUCKDB_PATH`). DuckDB is single-writer: `data/flux.duckdb.writer.lock` plus a transient `*.wal`. If Rill or a second Flux process opens the same file, the writer contends with it; run `CHECKPOINT` before copying the file. A systemd unit or other process supervisor is optional for a development host. On App Service the sync worker runs embedded in the web process (`FLUX_SYNC_WORKER_MODE=embedded`) and scheduled collectors are triggered **Azure App Service WebJobs**.

## Quick start

Prerequisites:

- Python 3.10+
- Node.js 20+
- PowerShell 7 recommended

Install:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r .\requirements.txt

Set-Location .\frontend
npm install
npm run build
Set-Location ..
```

Run the production-style local host. Authentication defaults to Entra and fails closed, so for local use enable the mock administrator first:

```powershell
$env:FLUX_AUTH_MODE = "mock"
$env:FLUX_ALLOW_MOCK_AUTH = "true"
python .\app.py
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765).

> **Version chip + two-plane note:** the health check `curl http://127.0.0.1:8765/api/health | jq .commit` should return the deployed short commit and the Shell must show the same commit in the header chip and footer. If they mismatch the stamped `version.json` wasn't baked. Rill on `8786` is a read-only analytical explore over the local DuckDB file, not required for the pipeline. In production the web serves analytical reads from immutable Blob snapshots (`FLUX_ANALYTICS_SNAPSHOT_MODE=snapshot`); local `direct` mode keeps the `writer.lock` lease for dev.

The launcher builds the frontend when needed (same port `8765`):

```powershell
.\\start-flux.ps1
```

### Development mode

Run the API:

```powershell
python .\\app.py
```

In another terminal:

```powershell
Set-Location .\\frontend
npm run dev
```

Open [http://localhost:5173](http://localhost:5173). Vite proxies `/api` to port `8765`.

For the same loop on a lab Kubernetes cluster, with a generated synthetic estate, no Azure access and the CI checks runnable in the pod, see [docs/DEV-LAB.md](docs/DEV-LAB.md) (`tilt up --port 10352`).

### Optional demonstration data

To evaluate all chart and enrichment states without an Azure connection:

```powershell
$env:FLUX_DEV_SEED = "true"
python .\app.py
```

Demo rows are inserted only when the DuckDB snapshot table is empty and are marked with demo source lineage.

## Identity model

Flux uses two independent identities:

- **People authenticate with Microsoft Entra ID.** App Service Authentication validates the user and injects the `X-MS-CLIENT-PRINCIPAL` claims payload. Flux maps roles or group IDs to `reader` and `admin`.
- **Flux authenticates to Azure with managed identity.** The application obtains a management token without a client secret and queries ARG, AdvisorResources, and Cost Management for the explicitly configured subscriptions.

Authorization:

| Flux role | Access |
|---|---|
| `reader` | Read access to every page and report, including Ask Flux |
| `admin` | All reader access plus integrations and synchronization, budgets, allocation, virtual tags, AI configuration, planning and decision edits (anomaly review, opportunity lifecycle, right-sizing boards, commitment decisions), operations health, and admin diagnostics |

Default Entra app-role values are `Flux.Reader` and `Flux.Admin`. Group object IDs can be mapped through environment settings instead.

`FLUX_AUTH_MODE` defaults to `entra`, which must sit behind correctly configured App Service Authentication; the application then trusts the principal header injected by App Service. For local development set `FLUX_AUTH_MODE=mock` and `FLUX_ALLOW_MOCK_AUTH=true` to get a mock administrator.

## Flux Intelligence

<img src="assets/flux-robot.svg" alt="" width="72" align="right">

**Flux Intelligence** is the umbrella capability. **Ask Flux** is its
conversational assistant, **Flux Signals** is the deterministic optimization
rule engine, and governed intelligence tools are the bounded report/evidence
APIs behind both experiences.

### Governed evidence, not database access

Most "AI for your data" tools hand a model a database connection and hope the
generated SQL is right. Flux does the opposite: the model has **no** database
connection, Azure credential, Rill endpoint, or arbitrary query interface. It
can call only **22 declared server-side tools** (30 with the knowledge service
enabled), each of which validates and
bounds its arguments before invoking the same governed services the UI uses.

The practical consequences:

- An answer is reproducible — every number came from a named tool over
  governed data, and the tools are listed with each reply.
- Coverage gaps are stated rather than papered over. If a subscription's cost
  export is missing, the answer says so before it states a total.
- The model cannot be prompted into reading something it was never granted;
  there is no query surface to redirect.

### What you can ask

Ask Flux answers questions across cost, changes, anomalies, optimization,
right-sizing, inventory, governance, and reporting — for example:

- *"What changed in amortized cost this month compared to last?"*
- *"Attribute this month's increase to specific resources."*
- *"Which VMs are the strongest right-sizing candidates?"*
- *"Where are telemetry coverage gaps limiting right-sizing decisions?"*
- *"How much are idle and orphaned resources costing me?"*
- *"What is my tag compliance rate, and where are the gaps?"*
- *"Explain how Flux calculates a cost anomaly."*

### What comes back

A reply is a validated structure, not free text. It can carry a summary,
Markdown, governed Recharts specifications, strict Mermaid diagrams, and — kept
deliberately separate — **retrieved facts**, **interpretation**, **limitations**,
and the **governed sources** invoked. Server-owned action links connect the
evidence back to the relevant Flux page, follow-up questions are offered, and a
per-answer performance breakdown shows where the time went. Every reply also
receives a deterministic 0–100 quality score covering structure, grounding,
partial-coverage disclosure, table validity, follow-up perspective, and summary
completeness.

### Access, retention, and cost

Both experiences — the contextual **Ask Flux** panel and the full-screen
**Intelligence Workspace** — require the existing `Flux.Reader` or `Flux.Admin`
application role. Prompts, validated replies, and the raw final response are
retained in the operational store (PostgreSQL in production) for 30 days for
administrator quality review; model reasoning
is never retained. Pseudonymous performance and usage metadata is retained for
the same period. Fast and deep-analysis profiles run through a swappable
provider adapter (DeepSeek, OpenRouter, or Azure AI Foundry), with a default USD
10 evaluation budget that stops requests at an estimated USD 8.

See [docs/FLUX-INTELLIGENCE.md](docs/FLUX-INTELLIGENCE.md) for the full tool
catalog, provider configuration, output controls, and known limitations.

## Connect Azure locally

The local provider uses the current Azure PowerShell session.

```powershell
Connect-AzAccount
```

Then:

1. Open **Administration** → **Connectors**.
2. Add the tenant ID if you want Flux to verify it.
3. Add one or more subscription IDs and friendly names.
4. Select **Save settings**.
5. Select **Sync Azure metadata**.

The identity needs permission to read resources and Cost Management data for the selected subscriptions. Sync is paginated and stores inventory, Advisor, and cost observations with independent source-completion state.

## Connect Azure with managed identity

In App Service:

1. Enable a system-assigned or user-assigned managed identity.
2. Grant that identity resource read access and `Microsoft.CostManagement/*/read` on every subscription Flux will query. One custom role with `Microsoft.CostManagement/*/read` and `Microsoft.ResourceGraph/resources/read` (described in [docs/entra-managed-identity.md](docs/entra-managed-identity.md)) covers both.
3. Enable App Service Authentication with Microsoft Entra ID and require authentication.
4. Add and assign `Flux.Reader` and `Flux.Admin` app roles, or configure group-ID mappings.
5. Set:

   ```text
   FLUX_AUTH_MODE=entra
   FLUX_ENTRA_TENANT_ID=<tenant-id>
   FLUX_ENTRA_ADMIN_ASSIGNMENTS=Flux.Admin
   FLUX_ENTRA_READER_ASSIGNMENTS=Flux.Reader
   ```

6. In Flux **Administration** → **Connectors**, select **App Service managed identity** and synchronize.

For a user-assigned identity, also set `FLUX_MANAGED_IDENTITY_CLIENT_ID` to its client ID. System-assigned identity requires no client ID setting.

See [docs/entra-managed-identity.md](docs/entra-managed-identity.md) for the complete deployment checklist and RBAC commands.

## Synchronization and schedules

Interactive and scheduled Azure synchronizations are persisted in `sync_runs`.
A singleton worker thread embedded in the web process (`FLUX_SYNC_WORKER_MODE=embedded`) claims queued requests and owns collection.
Inventory, Advisor, Flux Intelligence, Azure Policy, and Cost Management have independent
scheduled requests; DuckDB writes remain serialized through one writer holding the
PostgreSQL advisory-lock lease.
An independent retail-price WebJob runs every six hours, discovers newly observed
Advisor target SKU keys, and refreshes each cached Microsoft retail rate daily.
The read-only Flux right-sizing proposal is regenerated from governed evidence
every 72 hours by a daily due-check WebJob, and administrators can force the same
deterministic refresh from Administration. Planners copy the system board before
changing placements or purchase assumptions; scheduled refreshes never overwrite
human boards.
An independent daily-cost WebJob backfills 90 days on first collection, refreshes
only the latest 14 days thereafter, and evaluates finalized daily spend against a
matching-weekday median/MAD baseline. Initial and rolling queries are committed in
bounded, newest-first date windows. Completed windows survive later throttling or
database failures, while a partial initial scope remains retry-eligible rather
than being promoted to rolling refresh. If the Query API persistently fails for a
scope, an automated Cost Details fallback fills checkpointed calendar months,
up to four reports per daily run. It does not lengthen the primary Azure sync.
Every request records child source/scope attempts in `sync_source_runs`, allowing
recovery to skip completed scopes and retry only unfinished work.
If the worker exits, its sync lease is released and the replacement
worker recovers the unfinished request. Local development uses the same consumer
loop in embedded mode.

Default schedules (each triggered WebJob's `settings.job` is authoritative):

- Azure inventory and Policy posture daily at 10:00 UTC;
- Flux Intelligence daily at 10:30 UTC;
- Cost Management daily at 11:00 UTC;
- daily Cost Management history and anomaly evaluation at 12:30 UTC;
- idempotent FOCUS cost-export ingestion every six hours;
- Azure Advisor every six hours at `:45`;
- LogicMonitor discovery every six hours at `:10` and Azure Monitor at `:15`;
- incremental LogicMonitor metric collection every 30 minutes in rotating, checkpointed batches;
- Microsoft FinOps Toolkit v14 open data weekly on Sunday at 03:00 UTC;
- Flux right-sizing proposal due-check daily at 04:05 UTC (regenerates after 72 hours);
- retail prices every six hours at 01:15, price sheet daily at 08:50, commitments daily at 09:20, and the commitment optimizer daily at 05:30 UTC;
- AVD every two hours at `:30`, Log Analytics guest memory every six hours at `:35`, and disk tiering every six hours at 03:45;
- alerts and the VM power sampler every 15 minutes;
- the dormant-storage audit on Mondays at 05:00 UTC;
- knowledge materialization every six hours at `:20` and reconciliation daily at 06:40 UTC (when enabled).

## API

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/api/health` | Runtime and database health — includes `version: "2.0.0"` and `commit` (short commit, `settings.build_commit` from the stamped `version.json`) |
| `GET` | `/api/session` | Current Entra identity, roles, and permissions — plus `build: {version, commit, env}`, `features`, and `dataCurrency` (active/approved snapshot) rendered as Shell header chip + footer |
| `GET` | `/api/overview` | Dashboard metrics and chart series |
| `GET` | `/api/inventory` | Filtered, paginated current inventory |
| `GET` | `/api/inventory/export` | Full filtered, spreadsheet-safe current inventory export |
| `GET` | `/api/changes` | Filtered, paginated latest inventory changes |
| `GET` | `/api/changes/anomalies` | Current change-volume baselines and anomalies |
| `GET` | `/api/cost/anomalies` | Filtered daily cost anomalies, baseline evidence, and trend |
| `GET` | `/api/cost/anomalies/export` | Filtered, spreadsheet-safe anomaly export |
| `PUT` | `/api/cost/anomalies/review` | Admin-only anomaly investigation status |
| `GET` | `/api/reports/cost` | Native cost summary, breakdowns, and forecast |
| `GET` | `/api/reports/focus-cost` | Governed FOCUS charge-level investigation, coverage, and lineage |
| `GET` | `/api/reports/cost/export` | Filtered resource-level Cost Summary CSV |
| `GET` | `/api/reports/workload` | Native opportunity and retirement portfolio |
| `GET` | `/api/reports/workload/retirement/export` | Retirement candidate CSV |
| `GET` | `/api/reports/governance` | Azure Policy compliance posture |
| `GET` | `/api/reports/catalog` | Governed read-only measures and dimensions |
| `POST` | `/api/reports/catalog/validate` | Validate a report request against approved fields |
| `GET` | `/api/cost/anomalies/contributors` | Previous-week service/resource contributors |
| `GET` | `/api/evidence/opportunity` | Deterministic opportunity evidence package |
| `GET` | `/api/evidence/cost-anomaly` | Deterministic cost-anomaly evidence package |
| `GET` | `/api/recommendations/rightsizing` | Multi-source VM idle and Advisor-corroborated resize results |
| `GET` | `/api/recommendations/quality` | Advisor ID, semantic-action, resource-resolution, and actionability reconciliation |
| `GET` | `/api/integrations/finops-toolkit` | Imported Toolkit versions, checksums, and row counts |
| `GET` | `/api/opportunities` | Unified, filterable Azure Advisor and Flux Signals findings |
| `GET` | `/api/opportunities/export` | CSV export using the active opportunity filters |
| `GET` | `/api/integrations/azure` | Admin-only Azure integration settings and status |
| `PUT` | `/api/integrations/azure` | Admin-only save of Azure settings |
| `POST` | `/api/integrations/azure/sync` | Admin-only start of inventory, Advisor, Flux Intelligence, and cost synchronization |
| `GET` | `/api/integrations/cost-reconciliation` | Compare current, historical, and commitment coverage per subscription |
| `GET` | `/api/integrations/cost-history` | Daily cost-history runs, retries, and scope state |
| `GET` | `/api/operations/health` | Admin-only source, worker, cost-completeness, and recommendation health |
| `POST` | `/api/intelligence/performance` | Attach browser round-trip and render timing to an intelligence request |
| `GET` | `/api/intelligence/review` | Admin-only recent prompt, reply, feedback, and stage-timing review |
| `GET` | `/api/commitments/optimizer/status` | Commitment optimizer flag, algorithm version, latest run, and latest completed run |
| `GET` | `/api/commitments/optimizer/runs` | Commitment optimizer run history |
| `POST` | `/api/commitments/optimizer/runs` | Admin-only versioned commitment optimization run; returns the run detail |
| `GET` | `/api/commitments/optimizer/runs/{run_id}` | Run gates, scenarios, and exact recommendations |
| `GET` | `/api/commitments/optimizer/runs/{run_id}/hourly` | Hourly RI/SP/PAYG benefit evidence for a run |
| `GET` | `/api/commitments/optimizer/runs/{run_id}/manifest` | Admin-only versioned purchase manifest (JSON or CSV), excluding rejected lines |
| `GET` | `/api/commitments/optimizer/runs/compare` | Reproducible delta between two completed runs |
| `PUT` | `/api/commitments/optimizer/recommendations/{recommendation_id}/decision` | Admin-only approve/reject decision on a recommendation |
| `PUT` | `/api/commitments/optimizer/overrides` | Admin-only resource exclusion and override rules |
| `GET` | `/api/operations/pipeline` | Admin-only end-to-end pipeline + snapshot currency (`dataCurrency`) |
| `POST` | `/api/client-error` | Frontend `api.postClientError(area, error)` sink for silent-catch surfacing |
| `GET` | `/api/semantic` | Governed semantic catalog (`SEMANTIC_MODELS` + `SemanticCatalog`) |
| `POST` | `/api/semantic/query` | Governed semantic query (typed `SemanticQueryRequest` via `frontend/src/explore/semanticTypes.ts`) |
| `POST` | `/api/semantic/expert` | Validated read-only SQL from plain language (expert mode) |
| `POST` | `/mcp` | Read-only MCP endpoint for external AI agents (bearer token; off unless `FLUX_MCP_ENABLED` + `FLUX_MCP_TOKEN`): the semantic four and the governed Ask Flux reads — see [docs/MCP-ENDPOINT.md](docs/MCP-ENDPOINT.md) |
| `GET` | `/api/reports/virtual-tags` / `export` | Virtual-tag cost showback + CSV (`VirtualTagsReport`) |
| `POST` | `/api/virtual-tags/preview` | Admin-only preview of resources/cost impact before saving a virtual-tag rule |
| `POST` | `/api/remediation/reconcile` | Admin-only: map created ServiceNow `TASK…` numbers back onto Flux lifecycles |
| `PUT` | `/api/reports/fiscal-outlook/assumptions` | Admin-only planning assumptions (enabled + include-in-reports) for fiscal outlook |
| `GET` | `/api/reports/geography` | Geography × domain cost/ESR report |
| `GET/PUT` | `/api/integrations/budget-groups` | Budget group envelopes: reader `GET`; admin-only `PUT` upserts by id and removes groups absent from the payload (an empty payload clears all) |

The table lists the main routes; about 200 exist. Not listed here: knowledge graph (`/api/knowledge/*`, only when enabled), virtual-tag rules/dimensions/config change-sets, VM schedules, right-sizing boards and plans, further reports (fiscal outlook, commitments, executive summary, budgets, unit economics, savings, FOCUS analytics, allocation, tag hygiene, disk tiering, SQL workloads, storage audit), AVD (`/api/avd/*`), semantic SQL, intelligence chat, admin jobs/retention/audit/AI config, opportunity lifecycle and acknowledgements, telemetry, and VM watch. Interactive API documentation with every route is available at `/docs`.

## Data model

**Two-plane split:** operational state in **PostgreSQL** (`FLUX_OPERATIONAL_DATABASE_ENABLED=true` in production, `OperationalStore` pooled `pg8000`, `pg_try_advisory_lock(hashtext('flux-duckdb-writer'))` lease for the singleton writer, `analytics_apply_jobs`/`analytics_publications` + staged-payload registry, `throttle_state`, sync claims + retry state) — decomposed into domain mixins `api/virtual_tags_store.py`, `api/virtual_tags_config_store.py`, `api/cost_history_store.py`, `api/rightsizing_store.py`, `api/telemetry_store.py`, `api/planning_store.py`, `api/vm_power_hours_store.py` behind the `FluxDatabase` facade (commitment/intelligence/sync/reporting split pending). **Analytical state** in **DuckDB** (`data/flux.duckdb` default; `duckdb==1.4.5` exact-pinned, single-writer `*.wal`/`data/flux.duckdb.writer.lock`, which contends with Rill on `8786` (development only, see `rill/rill.yaml`), `CHECKPOINT` before any copy; App Service persistence `/home/data/flux.duckdb`, `WEBSITE_RUN_FROM_PACKAGE=1`). In `FLUX_ANALYTICS_SNAPSHOT_MODE=snapshot` the web reads an immutable Blob snapshot via `AnalyticsSnapshotManager` (lock-free); `direct` keeps the lease-guarded read path for dev.

- **PostgreSQL operational tables** (control plane): `azure_integration`, `sync_runs`, `sync_source_runs`, `cost_history_runs`/`cost_history_scope_runs`/`cost_history_request_attempts`, `cost_details_backfill_scopes`, `focus_import_runs`, `throttle_state`, `cost_management_quota_state`, `analytics_apply_jobs`, `analytics_publications`, `cost_anomaly_reviews`, `intelligence_usage_events`/`intelligence_transcript_events`, plus planning/budget, virtual-tag, opportunity lifecycle/acknowledgement, remediation, right-sizing plan, commitment optimizer, an optional feature, VM power, SLO and alert-state tables; staged payloads live under `FLUX_ANALYTICS_STAGING_DIRECTORY`. Tables below marked *(operational plane)* live here.

- *(operational plane)* `azure_integration` — one active Azure provider configuration.
- *(operational plane)* `sync_runs` — synchronization state and history.
- *(operational plane)* `sync_source_runs` — per-request, per-source and per-subscription attempts, row counts, retry attempts, and last-good retention status.
- `resource_snapshots` — append-only inventory and enrichment observations.
- `resources_current` — the newest complete inventory snapshot, so resources absent from a later ARG collection do not remain current.
- `cost_snapshots` / `costs_current` — actual and amortized month-to-date resource costs, retained independently for each successfully queried subscription and cost type.
- `daily_cost_history` — checkpointed actual and amortized daily cost grouped by resource and service, with collection lineage.
- `focus_export_manifests` and `focus_cost_charges` — idempotent FOCUS v1.0 charge-level lineage, coverage, pricing, commitment, resource, and raw source evidence; current FOCUS dates take precedence over Query API rows. (`focus_import_runs` is the FOCUS import run ledger; it is an **operational-plane** table — PostgreSQL in prod — not part of this analytical DuckDB set.)
- `cost_anomaly_runs`, `cost_anomaly_snapshots`, and `cost_anomalies_current` — method-versioned subscription, service, and resource evaluations; only anomalous findings and compact warming-up scopes are retained.
- *(operational plane)* `cost_anomaly_reviews` — administrator investigation state and notes, keyed to immutable anomaly evidence.
- *(operational plane)* `cost_history_runs` and `cost_history_scope_runs` — durable daily-history completion, failure, retry priority, and last-good status.
- *(operational plane)* `cost_details_backfill_scopes` — per-subscription, cost-type, and calendar-month checkpoints for the asynchronous Cost Details fallback.
- `policy_posture_snapshots` / `policy_posture_current` — assignment-level Azure Policy state summaries from ARG.
- `retail_price_snapshots` / `retail_prices_current` — append-only Azure Retail Prices attempts and last-good, unambiguous VM target rates keyed by region, SKU, OS/license profile, and currency.
- `commitment_cost_snapshots` / `commitment_costs_current` — actual month-to-date usage cost grouped by Meter ID and Pricing Model for the directional Reservation/Savings Plan eligible-cost view.
- `advisor_recommendation_snapshots` / `advisor_recommendations_current` — the latest complete active Advisor recommendation set.
- `rule_opportunity_snapshots` / `rule_opportunities_current` — versioned multi-finding Flux Signals observations with evidence and confidence.
- `opportunity_confidence_snapshots` / `opportunity_confidence_current` — reproducible heuristic scores built from persistence, corroboration, evidence freshness, and telemetry coverage.
- `opportunity_valuation_snapshots_v2` / `opportunity_valuation_current` — method-versioned gross and risk-adjusted monthly values with current Cost Management run rate, target retail meter, Advisor fallback, and calculation lineage.
- `inventory_drift_runs`, `inventory_changes`, and `inventory_change_anomalies` — reproducible consecutive-snapshot diffs and scope-level robust statistical baselines.
- `rightsizing_recommendation_snapshots` / `rightsizing_recommendations_current` — per-telemetry-run VM coverage status, governed utilization evidence, candidate action, and savings lineage.
- `telemetry_metric_samples` — deduplicated incremental LogicMonitor CPU, memory, disk, and network observations with 16-day default retention.
- *(operational plane)* `intelligence_usage_events` — 30-day request timing, token, cost, tool, error, feedback, and browser end-to-end telemetry.
- *(operational plane)* `intelligence_transcript_events` — 30-day administrator-reviewable prompts, validated replies, context, and raw final responses; model reasoning is excluded.
- `telemetry_collection_checkpoints` — per-LogicMonitor-device collection progress so later runs resume without re-reading long history.
- `source_sync_state` — successful collection markers that prevent a partial enrichment failure from replacing previously good source data.
- `finops_toolkit_*` — checksum-pinned Microsoft FinOps Toolkit v14 reference data and import provenance.

Resource snapshots include normalized fields for charting and filtering, raw ARG JSON, and nullable fields for:

- cost and source;
- utilization percentage and source;
- opportunity kind, reason, and estimated savings.

Cost, Advisor, and Flux Intelligence records retain their source, observation time, scope, and raw evidence. This makes LogicMonitor or another enrichment an adapter problem instead of a schema rewrite.

## Configuration

Copy `.env.example` values into your environment or deployment settings.

| Variable | Default | Purpose |
|---|---|---|
| `FLUX_HOST` | `127.0.0.1` | API bind host |
| `FLUX_PORT` | `8765` | API and built-frontend port |
| `FLUX_DUCKDB_PATH` | `data/flux.duckdb` | DuckDB file |
| `FLUX_FRONTEND_DIST` | `frontend/dist` | Built React assets |
| `FLUX_AZURE_PROVIDER` | `local_powershell` | Inventory provider |
| `FLUX_AZURE_POWERSHELL` | `pwsh` | PowerShell executable |
| `FLUX_AZURE_TIMEOUT_SECONDS` | `180` | ARG sync timeout |
| `FLUX_AZURE_MANAGEMENT_ENDPOINT` | `https://management.azure.com` | Azure Resource Manager endpoint and token scope |
| `FLUX_COST_MANAGEMENT_ENABLED` | `true` | Enable the independently scheduled actual/amortized cost collectors |
| `FLUX_COST_MANAGEMENT_API_VERSION` | `2025-03-01` | Cost Management Query and Generate Cost Details API version |
| `FLUX_COST_MANAGEMENT_TIMEOUT_SECONDS` | `120` | Timeout for each cost request |
| `FLUX_COST_MANAGEMENT_MAX_RETRIES` | `5` | Retry count for throttled or unavailable cost requests |
| `FLUX_COST_MANAGEMENT_REQUEST_DELAY_SECONDS` | `20` | Conservative base interval for shared, QPU-weighted pacing across cost jobs |
| `FLUX_COST_MANAGEMENT_CLIENT_TYPE` | `FluxFinOps` | Stable Cost Management client classification sent with every query |
| `FLUX_COST_MANAGEMENT_THROTTLE_COOLDOWN_SECONDS` | `30` | Additional pause after a persistent Cost Management 429 before the next scope |
| `FLUX_COST_HISTORY_INITIAL_DAYS` | `90` | One-time daily cost backfill window for a new subscription/cost type |
| `FLUX_COST_HISTORY_REFRESH_DAYS` | `14` | Rolling daily cost window refreshed after the first successful collection |
| `FLUX_COST_HISTORY_CHUNK_DAYS` | `14` | Maximum inclusive date span committed per daily-history transaction |
| `FLUX_COST_DETAILS_BACKFILL_ENABLED` | `true` | Use asynchronous Cost Details reports when a daily Query API scope fails |
| `FLUX_COST_DETAILS_MAX_REPORTS_PER_RUN` | `4` | Maximum monthly fallback reports generated by one daily job |
| `FLUX_COST_DETAILS_POLL_INTERVAL_SECONDS` | `20` | Default operation polling interval when Azure omits `Retry-After` |
| `FLUX_COST_DETAILS_MAX_POLL_ATTEMPTS` | `30` | Maximum polls for one asynchronous report |
| `FLUX_COST_DETAILS_CURRENT_REFRESH_DAYS` | `7` | Refresh cadence for a current-month fallback checkpoint |
| `FLUX_FOCUS_COST_ENABLED` | `true` | Enable independent FOCUS cost-export ingestion |
| `FLUX_FOCUS_STORAGE_ACCOUNT_URL` | deployment-specific; set explicitly | Cost-export storage account Blob URL |
| `FLUX_FOCUS_STORAGE_CONTAINER` | `cost-management` | Cost-export container |
| `FLUX_FOCUS_STORAGE_PREFIX` | `focus/` | Blob prefix scanned for manifests |
| `FLUX_FOCUS_LOCAL_PATH` | unset | Optional downloaded-export root for governed local backfill |
| `FLUX_FOCUS_MAX_MANIFESTS_PER_RUN` | `16` | Bound on new manifests imported by one worker run |
| `FLUX_COST_ANOMALY_LATENCY_DAYS` | `2` | Newest billed days excluded from anomaly evaluation |
| `FLUX_COST_ANOMALY_MINIMUM_HISTORY_DAYS` | `28` | Required age of a cost scope before classification |
| `FLUX_COST_ANOMALY_MINIMUM_BASELINE_POINTS` | `4` | Required matching-weekday observations |
| `FLUX_COST_ANOMALY_BASELINE_WEEKS` | `8` | Maximum prior matching weekdays in the seasonal baseline |
| `FLUX_COST_ANOMALY_THRESHOLD_K` | `3.5` | Robust median/MAD score required for an anomaly |
| `FLUX_COST_ANOMALY_MINIMUM_INCREASE` | `10` | Minimum daily absolute increase in the row currency |
| `FLUX_SYNC_WORKER_MODE` | `embedded`; `external` when `WEBSITE_SITE_NAME` is set | Embedded consumer in the web process or the singleton continuous WebJob. The deploy workflow sets `embedded` (the worker runs inside gunicorn) |
| `FLUX_OPERATIONAL_DATABASE_ENABLED` | `false`; set `true` on App Service | Use PostgreSQL (`OperationalStore`, `pg8000`, pool 8, `FLUX_OPERATIONAL_DATABASE_URL`) for sync/publish/throttle state — required for advisory-lock writer lease |
| `FLUX_OPERATIONAL_DATABASE_URL` | `` (use a Key Vault reference on App Service) | PostgreSQL connection string (operational plane) |
| `FLUX_ANALYTICS_SNAPSHOT_MODE` | `snapshot` on App Service or when `FLUX_ENV` is `prod` (its default); `.env.example` sets `direct` | `direct` = mutable DuckDB with `writer.lock` lease; `snapshot` = immutable published snapshot via `AnalyticsSnapshotManager` (lock-free) |
| `FLUX_ANALYTICS_SNAPSHOT_PUBLISH` | `false` | Publish a validated immutable snapshot after each data-writing job (`SnapshotPublisher`) |
| `FLUX_SNAPSHOT_STORAGE_ACCOUNT_URL` / `FLUX_SNAPSHOT_CONTAINER` | `` / `flux-analytics-snapshots` | Private Blob storage for versioned immutable snapshots |
| `FLUX_ANALYTICS_STAGING_DIRECTORY` | `./data/staging` | Staged analytical payloads awaiting the singleton writer (`stage_payload` via advisory-lock `idx_analytics_apply_jobs_key`) |
| `FLUX_SYNC_CLAIM_LEASE_SECONDS` | `900` | Lease for `sync_runs` claims (`claim_next_sync` `FOR UPDATE SKIP LOCKED` + `singleton_lease`) |
| `FLUX_WIKI_BASE_URL` | deployment-specific; set explicitly | Wiki.js base URL for the `search_wiki` tool |
| `FLUX_AI_PROVIDER` | `deepseek` | Swappable provider (`deepseek`/`openrouter`/`foundry`), admin-switchable under Administration → AI (no restart) |
| `FLUX_CORS_ORIGINS` | `` (closed) | Allowed origins (default-closed, no `*` with credentials) — set explicitly in production |
| `FLUX_DUCKDB_MEMORY_LIMIT` / `FLUX_DUCKDB_TEMP_DIRECTORY` | unset (no cap) / `<database directory>/.duckdb-tmp` | DuckDB memory cap + temp spill (ART PKs avoided on >1M-row tables). On App Service keep the temp directory under `/home/data` |
| `FLUX_SYNC_WORKER_POLL_SECONDS` | `5` | Queue polling interval for the durable sync worker |
| `FLUX_DRIFT_MIN_BASELINE_POINTS` | `5` | Completed drift intervals required before anomaly classification |
| `FLUX_DRIFT_MAD_THRESHOLD` | `3` | Median absolute deviation threshold for unusual change volume |
| `FLUX_RIGHTSIZING_MIN_WINDOW_DAYS` | `14` | Required governed telemetry evidence window |
| `FLUX_RIGHTSIZING_MIN_COVERAGE_PERCENT` | `70` | Minimum CPU sample coverage for classification |
| `FLUX_RIGHTSIZING_IDLE_CPU_P95` | `5` | Maximum CPU p95 for an idle candidate |
| `FLUX_RIGHTSIZING_IDLE_CPU_MAXIMUM` | `20` | Peak CPU guardrail that protects periodic workloads |
| `FLUX_RIGHTSIZING_IDLE_NETWORK_P95_BYTES` | `52428800` | Maximum hourly p95 for each network direction |
| `FLUX_RIGHTSIZING_REVIEW_CPU_P95` | `30` | Headroom threshold for Advisor-corroborated resizing |
| `FLUX_RIGHTSIZING_MEMORY_REVIEW_PERCENT` | `80` | Memory p95 guardrail that prevents an automatic action |
| `FLUX_RIGHTSIZING_CPU_DISAGREEMENT_PERCENT` | `20` | Maximum CPU p95 difference before independent sources require review |
| `FLUX_TELEMETRY_BOOTSTRAP_ROOT` | `./data/telemetry-bootstrap` locally; `/home/data/telemetry-bootstrap` in App Service | Root containing `logicmonitor` and `azure-monitor` historical extracts |
| `FLUX_LOGICMONITOR_ACCOUNT` | empty | LogicMonitor account subdomain |
| `FLUX_LOGICMONITOR_GROUP_IDS` | `4,5` | Linux and Windows device groups used for discovery |
| `FLUX_LOGICMONITOR_REQUEST_DELAY_MS` | `250` | Minimum spacing before LogicMonitor API requests |
| `FLUX_LOGICMONITOR_METRIC_BATCH_SIZE` | `12` | Least-recently-checkpointed matched devices per half-hour run |
| `FLUX_LOGICMONITOR_INITIAL_WINDOW_HOURS` | `8` | First incremental collection window for a matched device |
| `FLUX_LOGICMONITOR_MAXIMUM_WINDOW_HOURS` | `12` | Maximum catch-up window advanced by one run |
| `FLUX_LOGICMONITOR_METRIC_HISTORY_DAYS` | `14` | Rolling governed summary window |
| `FLUX_LOGICMONITOR_METRIC_RETENTION_DAYS` | `16` | Raw incremental sample retention (at least the history window plus 2 days; keep equal to `FLUX_TELEMETRY_SAMPLE_RETENTION_DAYS`) |
| `FLUX_LOGICMONITOR_MAXIMUM_INSTANCES` | `8` | Per-datasource instance bound for disk and network collection |
| `LM_BEARER_TOKEN` | empty | LogicMonitor bearer token; resolve it from Key Vault on App Service |
| `FLUX_INTELLIGENCE_SNAPSHOT_AGE_DAYS` | `30` | Age threshold for the aged-snapshot review rule |
| `FLUX_INTELLIGENCE_REQUIRED_TAGS` | empty | Comma-separated required allocation tags; empty retains the any-tag rule |
| `FLUX_INTELLIGENCE_TAG_EXCLUDED_TYPES` | empty | Comma-separated resource types excluded from tag findings |
| `FLUX_FINOPS_TOOLKIT_AHB_ENABLED` | `true` | Emit review-only Windows and SQL VM Hybrid Benefit eligibility findings adapted from Toolkit v14 |
| `FLUX_FINOPS_TOOLKIT_CACHE_ROOT` | `data/finops-toolkit` locally; `/home/data/finops-toolkit` in App Service | Verified Toolkit open-data download cache |
| `FLUX_RETAIL_PRICES_ENDPOINT` | `https://prices.azure.com/api/retail/prices` | Microsoft Azure Retail Prices endpoint |
| `FLUX_RETAIL_PRICES_API_VERSION` | `2023-01-01-preview` | Retail Prices API version |
| `FLUX_RETAIL_PRICES_TIMEOUT_SECONDS` | `30` | Timeout for one region/SKU/profile price request |
| `FLUX_RETAIL_PRICES_REQUEST_DELAY_MS` | `100` | Deliberate spacing between retail price requests |
| `FLUX_RETAIL_PRICES_REFRESH_HOURS` | `12` | Age before a previously attempted price key is refreshed |
| `FLUX_RETAIL_PRICES_HOURS_PER_MONTH` | `730` | Governed hourly-to-monthly target cost assumption |
| `FLUX_COMMITMENT_OPTIMIZER_ENABLED` | `false` | Enable the hourly Azure Commitment Purchase Optimizer page, API, and WebJob |
| `FLUX_COMMITMENT_OPTIMIZER_LOOKBACK_DAYS` | `30` | Default optimizer lookback window |
| `FLUX_COMMITMENT_OPTIMIZER_RISK_PROFILE` | `balanced` | Default optimizer risk profile (conservative/balanced/aggressive) |
| `FLUX_COMMITMENT_OPTIMIZER_DEFAULT_TERM` | `P1Y` | Default optimizer commitment term |
| `FLUX_COMMITMENT_OPTIMIZER_MIN_MONTHLY_SAVINGS` | `100` | Minimum modeled monthly savings for a positive purchase gate |
| `FLUX_COMMITMENT_BENEFIT_UTILIZATION_ENABLED` | `false` | Collect realized benefit utilization for reconciliation |
| `FLUX_COMMITMENT_RECONCILIATION_TOLERANCE_PCT` | `10` | Azure reconciliation variance tolerance |
| `FLUX_COMMITMENT_OPTIMIZER_UTILIZATION_REVIEW_THRESHOLD` | `0.7` | Modeled utilization below this raises a re-optimization review event |
| `FLUX_COMMITMENT_OPTIMIZER_ALLOW_EXPIRY_UTILIZATION` | `0.4` | Expiring commitments below this are advised to lapse rather than renew |
| `FLUX_COMMITMENT_OPTIMIZER_EXPIRY_REVIEW_DAYS` | `60` | Commitments expiring within this window surface renewal planning |
| `FLUX_COMMITMENT_OPTIMIZER_CHANGE_MATERIALITY_PCT` | `10` | Savings drift between runs above this is flagged as a material change |
| `FLUX_BACKUP_STORAGE_ACCOUNT_URL` | empty | Blob service URL; when set, successful syncs upload a checkpointed DuckDB backup |
| `FLUX_BACKUP_CONTAINER` | `flux-backups` | Private Blob container for database backups |
| `FLUX_BACKUP_RETENTION_DAYS` | `30` | Age after which Flux-owned backup blobs are pruned |
| `FLUX_MANAGED_IDENTITY_CLIENT_ID` | empty | Optional user-assigned managed identity client ID |
| `FLUX_AUTH_MODE` | `entra` | `mock` or `entra`. Defaults to `entra` so a missing setting fails closed. |
| `FLUX_ALLOW_MOCK_AUTH` | `false` | Required alongside `FLUX_AUTH_MODE=mock`; without it mock auth serves 503. Local development only. |
| `FLUX_ENTRA_TENANT_ID` | empty | Required tenant boundary in Entra mode |
| `FLUX_ENTRA_ADMIN_ASSIGNMENTS` | `Flux.Admin` | Admin app-role values or group IDs |
| `FLUX_ENTRA_READER_ASSIGNMENTS` | `Flux.Reader` | Reader app-role values or group IDs |
| `FLUX_INTELLIGENCE_AI_ENABLED` | `false` | Enables the assistant API |
| `FLUX_DEEPSEEK_API_KEY` | empty | Backend-only provider credential; use a Key Vault reference on App Service |
| `FLUX_DEEPSEEK_CHAT_MODEL` | `deepseek-v4-flash` | Default assistant model |
| `FLUX_DEEPSEEK_BENCHMARK_MODEL` | `deepseek-v4-pro` | Explicit benchmark profile |
| `FLUX_AI_BUDGET_USD` | `10` | Evaluation budget |
| `FLUX_AI_STOP_AT_USD` | `8` | Estimated-cost stop/report threshold |
| `FLUX_AI_USAGE_RETENTION_DAYS` | `30` | Metadata-only usage retention |
| `FLUX_AI_TRANSCRIPT_RETENTION_DAYS` | `30` | Prompt/reply review retention; set to `0` to disable transcript storage |
| `FLUX_AI_SLOW_REQUEST_MS` | `20000` | End-to-end threshold used by Intelligence quality diagnostics |
| `FLUX_AI_MAX_TOOL_CALLS` | `12` | Maximum bounded governed tool calls per request |
| `FLUX_AI_TOOL_CACHE_SECONDS` | `30` | In-process TTL for identical bounded read-tool results |
| `FLUX_ENV` | `prod` | Environment name; a non-prod value makes `direct` the snapshot-mode default |
| `FLUX_ALLOW_DUCKDB_OPERATIONAL_FALLBACK` | `false` | On App Service, Flux refuses to start without PostgreSQL unless this is set |
| `FLUX_OPERATIONAL_POOL_SIZE` | `8` | PostgreSQL operational pool size |
| `FLUX_ANALYTICS_SNAPSHOT_RETENTION` / `FLUX_ANALYTICS_SNAPSHOT_DAILY_RETENTION_DAYS` | `5` / `14` | Published snapshots kept, plus one daily snapshot for this many days |
| `FLUX_ANALYTICS_SNAPSHOT_REFRESH_SECONDS` | `60` | How often the web checks for a newer approved snapshot |
| `FLUX_ANALYTICS_HISTORY_RETENTION_DAYS` | `60` | Analytical history retention |
| `FLUX_TELEMETRY_SAMPLE_RETENTION_DAYS` | `16` | Raw telemetry sample retention |
| `FLUX_AZURE_MONITOR_DAYS` / `FLUX_AZURE_MONITOR_BATCH_SIZE` | `14` / `200` | Azure Monitor summary window and batch size |
| `FLUX_LOG_ANALYTICS_WORKSPACE_ID` / `FLUX_AMA_LOG_ANALYTICS_WORKSPACE_ID` | empty | Log Analytics workspaces for guest-memory telemetry |
| `FLUX_AVD_ENABLED` | `true` | Azure Virtual Desktop collection and reporting |
| `FLUX_KNOWLEDGE_ENABLED` | `false` | Knowledge graph and estate map |
| `FLUX_MCP_ENABLED` / `FLUX_MCP_TOKEN` | `false` / empty | Read-only `/mcp` endpoint and its bearer token |
| `FLUX_OPENROUTER_API_KEY` / `FLUX_OPENROUTER_BASE_URL` | empty / `https://openrouter.ai/api/v1` | OpenAI-compatible provider; the base URL can point at any compatible gateway (for example LiteLLM) |
| `FLUX_OPENROUTER_CHAT_MODEL` / `FLUX_OPENROUTER_BENCHMARK_MODEL` | `google/gemini-2.5-flash-lite` / `openai/gpt-4.1-mini` | OpenAI-compatible provider models |
| `FLUX_FOUNDRY_ENDPOINT` / `FLUX_FOUNDRY_API_KEY` / `FLUX_FOUNDRY_CHAT_MODEL` | empty | Azure AI Foundry provider |
| `FLUX_AI_MAX_TOOL_CALLS_DEEP` / `FLUX_AI_MAX_OUTPUT_TOKENS` | `24` / `4096` | Deep-analysis tool-call bound and response token cap |
| `FLUX_WIKI_API_TOKEN` | empty | Wiki.js token for `search_wiki`; use a Key Vault reference on App Service |
| `FLUX_ALERT_WEBHOOK_URL` | empty | Teams/Slack webhook for the `flux-alerts` job; empty disables it |
| `FLUX_SERVICENOW_INSTANCE_URL` | deployment-specific; set explicitly | ServiceNow instance for remediation packages (other `FLUX_SERVICENOW_*` settings set table, group, priority, and due days) |
| `FLUX_SQL_WORKLOAD_SEED` | `false` | Apply the SQL workload virtual tag after each sync |
| `FLUX_RECOVER_DATABASE_FROM_LATEST_BACKUP` | `false` | Restore the DuckDB file from the latest legacy Blob backup at startup |
| `FLUX_DEV_SEED` | `false` | Seed demo data into an empty database |

## Verification

```powershell
python -m pip install -r .\requirements.txt -r .\requirements-dev.txt -c .\constraints.txt
python .\scripts\ci_postgres.py start   # throwaway PostgreSQL; prints FLUX_TEST_POSTGRES_URL to set in your shell
python .\scripts\run_tests_parallel.py   # what CI runs; `python -m unittest discover -s .\tests` for a serial run
Set-Location .\frontend
npm run lint    # tsc + eslint, zero warnings
npm run build
npm run test:e2e   # optional Playwright suite; CI does not run it
```

Without `FLUX_TEST_POSTGRES_URL` the PostgreSQL-backed tests skip.

## Maturity

**Current maturity:** production-capable on Azure App Service; most areas are Beta or Alpha. Per-report maturity (`production` / `preview`) is declared in `api/report_catalog.py`.

| Area | Maturity | Notes |
|---|---|---|
| React application shell | Beta | Modular pages, responsive layout, production build, hash routing with lazy-loaded pages, and a one-time reload when a chunk goes missing after a deploy. Playwright end-to-end and axe accessibility specs; no unit tests. |
| Dashboard | Beta | Rich inventory charts, a governed valued-action total, honest telemetry coverage states, directional commitment coverage, and realized savings. Per-source freshness and current/history/commitment cost reconciliation live in Administration. |
| ARG inventory | Beta | Paginated collection through local Az or App Service managed identity. |
| Azure Advisor | Beta | Active, untracked recommendations of every category are collected through ARG (Cost and Performance feed Opportunities by default; Security, HighAvailability and OperationalExcellence feed the SQL report's Posture section), semantically de-duplicated before storage, retain savings lineage, and are regression-checked by ID, semantic action, resource identity, and actionability. |
| Flux Signals | Alpha | Versioned deterministic rules for VM state, disks, snapshots, Public IPs, NICs, NAT gateways, load balancers, application gateways, VNet gateways, App Service plans, availability sets, NSGs, Basic SKU retirements, storage modernization, and tagging, plus a telemetry-backed premium-disk review; findings retain evidence and confidence. Catalog: [docs/FLUX-SIGNAL-RULES.md](docs/FLUX-SIGNAL-RULES.md). |
| FinOps Toolkit compatibility | Alpha | MIT-attributed, checksum-pinned v14 reference datasets plus review-only Windows and SQL VM Hybrid Benefit rules with upstream lineage; also feeds commitment eligibility. |
| Opportunities | Beta | Default actionable queue, separate portfolio/evidence/governance views, semantic and source-ID de-duplication, Advisor/Flux corroboration, explicit right-sizing rationale, provenance-aware valuation, acknowledgement lifecycle (planned, accepted risk, snoozed, plan-linked), ServiceNow remediation packages, and filtered CSV export. |
| Inventory drift | Alpha | Exact create/delete/resize/retier/retag/move/reconfiguration diffs with method-versioned evidence and median/MAD scope baselines. |
| Synchronization operations | Beta | Independently scheduled source requests, persisted scope checkpoints in the PostgreSQL operational store (`FOR UPDATE SKIP LOCKED` claims), restart recovery, an administrator health center, next-run expectations, worker-stall detection, last-good retention, and one singleton worker (PostgreSQL advisory-lock lease) as the only DuckDB writer. |
| Two-plane data model | Beta | PostgreSQL operational plane (`OperationalStore`) plus a DuckDB analytical plane with append-only history and materialized `*_current` tables, served to the web as immutable, checksummed Blob snapshots (`FLUX_ANALYTICS_SNAPSHOT_MODE=snapshot`). |
| Backup and recovery | Alpha | With snapshot publishing on, versioned analytics snapshots are kept (default latest 5 plus one daily for 14 days); the operational plane relies on the PostgreSQL server's managed backups. The legacy managed-identity Blob upload of checkpointed DuckDB files runs only when snapshot publishing is off, and recovery (`api/recovery.py`) restores from those legacy backups only. A restore path for the two-plane layout is not yet automated. |
| Cost Management | Beta | Resource cost plus Resource GUID/Pricing Model summaries, subscription/source checkpoints, persisted retry timing, Microsoft QPU retry-header support with a tenant-wide quota reservation, partial-success retention, and an automated Cost Details fallback. |
| FOCUS cost ledger | Beta | Independent six-hourly ingestion of FOCUS v1.0 cost exports into an idempotent, manifest-keyed charge ledger with coverage, pricing, and commitment lineage; superseded windows are pruned. |
| Cost anomalies | Beta | Durable per-scope history state, explicit billed-data latency, matching-weekday median/MAD evaluation, usage/rate decomposition (`cost-usage-rate-split-v1`), review workflow, CSV/evidence export, and explainable subscription/service/resource findings. |
| Cost Analysis | Alpha | Azure-style cross-subscription cost analysis workspace. |
| Native reporting | Beta (core) / Alpha (preview) | Cost summary, workload/retirement portfolio, virtual-tag showback, and cost anomalies are catalogued `production`; FOCUS, governance (Azure Policy posture), SQL, AVD, disk tiering, dormant storage, financial planning (fiscal outlook, budgets, executive workbook), geography, and an optional feature are newer or `preview`. |
| Virtual tags and allocation | Beta | Rule-based virtual tags with preview, versioned config change-sets with rollback, and showback/chargeback reporting. |
| Commitments | Alpha | Reservation and savings-plan inventory, `benefitRecommendations`, utilization, and effective savings rate. |
| Commitment Optimizer | Alpha | Hourly RI/Savings Plan portfolio simulation on contracted prices with purchase-ready gates, versioned manifests, and scenario comparison; off unless `FLUX_COMMITMENT_OPTIMIZER_ENABLED`. |
| Azure Monitor telemetry | Alpha | Independent six-hour WebJob collects rolling 14-day VM CPU, network, and disk summaries in bounded batches, plus a separate Log Analytics guest-memory job; coverage is reconciled by subscription and VM detail exposes the governed decision rationale. |
| Multi-source right-sizing | Alpha | Every VM receives an explicit coverage state. CPU, memory, and network evidence is reconciled conservatively; material source disagreement requires review, and resize targets require Azure Advisor corroboration. Planning boards, placement economics, and a deterministic Flux proposal regenerated every 72 hours. |
| LogicMonitor | Alpha | Key Vault-backed authentication, independent identity discovery, rotating per-device checkpoints, deduplicated CPU/memory/disk/network samples, governed retention, and rolling summaries with lineage. |
| AVD | Alpha | Azure Virtual Desktop estate, cost, profile, and workbook reporting with a two-hourly WebJob and an AVD assistant. |
| Entra authorization | Beta | Easy Auth principal decoding, tenant validation, app-role/group mapping, and API enforcement. |
| Managed identity | Beta | Secretless ARG, Advisor, Cost Management, Azure Monitor/Log Analytics, Blob (exports, snapshots, backups), and Microsoft Graph calls with system- or user-assigned identity selection. |
| Azure administration | Beta | Admin-only subscription configuration and synchronization, plus AI configuration, jobs, retention, database health, audit, VM schedules, budgets, and virtual-tag configuration. |
| Price enrichment | Alpha | Explicit Advisor VM target SKUs are matched to unambiguous Microsoft retail hourly meters (pay-as-you-go plus 1- and 3-year RI/Savings Plan) with OS/AHB handling, a six-hourly refresh of keys older than 12 hours, and separate actual-versus-retail lineage. Contracted rates come from the daily PriceSheet export (`price_sheet_current`) and feed the Commitment Optimizer, disk tiering, right-sizing plans, and the semantic layer; Advisor-target valuation is still retail-only. |
| Rill | Alpha/optional | Local read-only external-DuckDB connector, governed models across cost, anomalies, commitments, FOCUS, AVD, and utilization, metrics views, and explores; not a production dependency. |
| Ask Flux assistant | Alpha | Governed aggregate and FOCUS cost investigation, fast/deep-analysis routing, safe response repair/fallback, GFM Markdown/chart/Mermaid outputs, server-owned evidence links, deterministic per-answer quality scoring, bounded tool caching, administrator transcript review, and explicit stage bottleneck diagnostics. |
| Explore, semantic layer, and MCP | Alpha | Governed semantic queries, validated read-only SQL from plain language, curated dashboards, and a bearer-token read-only `/mcp` endpoint (off by default). |
| Knowledge graph / Estate map | Alpha (flagged) | Materialized estate graph and map behind `FLUX_KNOWLEDGE_ENABLED`. |
| Alerts and observability | Alpha | Outbound pipeline alerts, in-app alerts, SLOs, operations health, and structured JSON logging with trace IDs. |

## Production gaps

Before production deployment:

1. Configure and validate Easy Auth, app-role assignments, managed identity, and subscription RBAC in the target App Service.
2. Ensure the application cannot be reached through a route that bypasses Easy Auth.
3. Set `FLUX_ALERT_WEBHOOK_URL` (Key Vault reference) to an approved destination so the existing `flux-alerts` job sends operational-health notifications.
4. Monitor the incremental LogicMonitor collector through its first 14-day rolling-history warm-up and tune batch size against observed API limits.
5. Run the production smoke script (`scripts/Test-FluxProduction.ps1`) from `deploy.yml` and assign a non-human Flux.Reader identity for its authenticated branch.
6. Complete model-service procurement/privacy review, adversarial evaluation,
   stakeholder acceptance criteria, distributed budget enforcement, and
   service-failover design before wider use of Flux Intelligence.
