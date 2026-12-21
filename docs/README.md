# Flux documentation

> **Build `2.0.0`** — `version.json` is stamped at deploy time (the deploy workflow's "Stamp build version" step), resolved at runtime as `settings.build_commit` (`api/config.py: _resolve_build_commit`), and surfaced via `GET /api/health` (`commit`), `GET /api/session` (`build: {version, commit}` + `dataCurrency`), and the Shell header chip + footer (`frontend/src/components/Shell.tsx`). See [architecture.md](architecture.md) for the contract.

One index for everything: architecture, data ingestion, FinOps methods, AI, and operations. Start with the [project README](../README.md) for product scope and quick start, or [fluxop.ai](https://fluxop.ai) for the product overview.

**Ports (authoritative):** Flux dev **`8765`** — `FLUX_PORT`, `frontend/vite.config.ts` proxy, `playwright.config.ts` baseURL, `start-flux.ps1`; Rill dev **`8786`** (`rill/`); App Service `8000` (`FLUX_HOST=0.0.0.0`, `FLUX_PORT=8000` safety-net applied at deploy). **Databases:** local `data/flux.duckdb`; single-writer WAL/`data/flux.duckdb.writer.lock` contends with Rill (`CHECKPOINT` before any copy); App Service persistence is `/home/data/flux.duckdb`, not `wwwroot`; on App Service scheduled collection runs as WebJobs.

## Architecture and platform

| Document | Covers |
|---|---|
| [architecture.md](architecture.md) | System design, module boundaries, ports (`8765`/`8786`/`8000`), version/build contract (`2.0.0` + short commit), and the extension model |
| [postgres-duckdb-migration-inventory.md](postgres-duckdb-migration-inventory.md) | Table-by-table state inventory backing the PostgreSQL transition (with WAL/`writer.lock` guidance) |
| [entra-managed-identity.md](entra-managed-identity.md) | Microsoft Entra setup: app roles, managed identity, and RBAC deployment checklist (with deploy build-stamping context) |

## Cost data and ingestion

| Document | Covers |
|---|---|
| [FOCUS-COST-INGESTION.md](FOCUS-COST-INGESTION.md) | FOCUS v1.0 export ingestion: storage layout, manifests, and the importer contract |
| [FOCUS-COST-INGESTION-FAQ.md](FOCUS-COST-INGESTION-FAQ.md) | Four ingestion trucks (A Query API / B Cost Details / C FOCUS Blob / D local replay), FOCUS precedence, and `focus_import_runs` ledger |
| [COMMITMENT-OPTIMIZER.md](COMMITMENT-OPTIMIZER.md) | Hourly RI/SP portfolio simulation, manifest, gates, and scenario comparison |
| [AZURE-COST-MANAGEMENT-THROTTLING.md](AZURE-COST-MANAGEMENT-THROTTLING.md) | Query API throttling behavior and how collection stays inside it |
| [FINOPS-TOOLKIT-UPSTREAM.md](FINOPS-TOOLKIT-UPSTREAM.md) | Checksum-pinned Microsoft FinOps Toolkit reference data |

## FinOps methods

| Document | Covers |
|---|---|
| [FINANCIAL-PLANNING-FORECAST-METHOD.md](FINANCIAL-PLANNING-FORECAST-METHOD.md) | The governed forecasting method behind the fiscal-year outlook |
| [FLUX-SIGNAL-RULES.md](FLUX-SIGNAL-RULES.md) | The versioned read-only rules that produce Flux Signals findings |
| [DISK-TIERING.md](DISK-TIERING.md) | Premium SSD to Standard SSD tier-down: metrics collection, method, permissions, and limits |
| [SQL-WORKLOADS.md](SQL-WORKLOADS.md) | SQL workloads: the classifier (SQL VMs, SQL IaaS registrations, Azure SQL, Arc SQL, dependencies), the shipped `workload = SQL` virtual tag and its seed, and the Reports → SQL page with licence, cost, right-sizing, disk tiering, on-hours and the Posture section (Azure SQL server exposure and identity, Advisor beyond cost, activity log) |
| [AVD-MONITORING.md](AVD-MONITORING.md) | Azure Virtual Desktop monitoring: inventory and diagnostics discovery, the Log Analytics streams Flux collects (connections, errors, host health, autoscale, performance counters), prerequisites (Log Analytics Reader, diagnostic settings, the AVD Insights DCR and its cost) and settings |
| [FINOPS-RULE-TRADEOFF-SIMULATOR.md](FINOPS-RULE-TRADEOFF-SIMULATOR.md) | Trade-off simulation for rule thresholds |
| [REPORTING-PARITY.md](REPORTING-PARITY.md) | Parity mapping between native Flux reports and Microsoft FinOps Toolkit reports |

## Intelligence

| Document | Covers |
|---|---|
| [FLUX-INTELLIGENCE.md](FLUX-INTELLIGENCE.md) | **Ask Flux**: the governed tool catalog, the mutation boundary, provider configuration (DeepSeek / OpenRouter / Azure AI Foundry), output controls, retention, performance accounting, and known limitations |
| [MCP-ENDPOINT.md](MCP-ENDPOINT.md) | **`POST /mcp`**: the read-only MCP endpoint for external AI agents — protocol, bearer-token auth and enablement (`FLUX_MCP_ENABLED`, `FLUX_MCP_TOKEN`, the Easy Auth path exclusion), the semantic four plus the governed tools, fronting it with a narrower MCP server, token rotation, and the seam for moving the reads out of the Flux process |

## Operations

| Document | Covers |
|---|---|
| [VIRTUAL-TAGS.md](VIRTUAL-TAGS.md) | Virtual tag rules, imports, and provenance |
| [DEV-LAB.md](DEV-LAB.md) | The Tilt lab loop: Flux in a lab-cluster namespace on a synthetic estate (`scripts/lab_seed.py`), offline, with file sync, uvicorn reload, Vite HMR and the CI checks run in the pod |
