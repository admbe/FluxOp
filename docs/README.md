# Flux documentation


One index for everything: architecture, data ingestion, FinOps methods, AI, and operations. Start with the [project README](../README.md) for product scope and quick start, or [fluxop.ai](https://fluxop.ai) for the product overview.

**Ports (authoritative):** Flux dev **`8765`** on `192.0.2.10` (`flux.example.com` inside Contoso VPN) — `FLUX_PORT`, `frontend/vite.config.ts` proxy, `playwright.config.ts` baseURL, `start-flux.ps1`; Rill dev **`8786`** (`rill/`); production `8000` (`FLUX_HOST=0.0.0.0`, `FLUX_PORT=8000` safety-net in `.gitea/workflows/deploy.yml`). **Databases:** dev host dev `data/flux.duckdb` ~22 MB, prod snapshot `~/flux-prod-20260808.duckdb` ~9.4 GB; single-writer WAL/`data/flux.duckdb.writer.lock` contention with Rill (must `CHECKPOINT` before copy); App Service persistence is `/home/data/flux.duckdb`, not `wwwroot`; dev `flux.service` (systemd on `185`) is optional — prod uses WebJobs.

## Architecture and platform

| Document | Covers |
|---|---|
| [architecture.md](architecture.md) | System design, module boundaries, ports (`8765`/`8786`/`8000`), version/build contract (`2.0.0`+`60d6a54`), and the extension model |
| [postgres-duckdb-migration-inventory.md](postgres-duckdb-migration-inventory.md) | Table-by-table state inventory backing the PostgreSQL transition (with 22 MB dev / 9.4 GB prod DB realities and WAL/`writer.lock` guidance) |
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
| [AVD-MONITORING.md](AVD-MONITORING.md) | Azure Virtual Desktop monitoring: inventory and diagnostics discovery, the Log Analytics streams Flux collects (connections, errors, host health, autoscale, performance counters), prerequisites (Log Analytics Reader, diagnostic settings, the AVD Insights DCR and its cost), settings and the three-PR delivery |
| [FINOPS-RULE-TRADEOFF-SIMULATOR.md](FINOPS-RULE-TRADEOFF-SIMULATOR.md) | Trade-off simulation for rule thresholds |
| [REPORTING-PARITY.md](REPORTING-PARITY.md) | Parity mapping between native Flux reports and Microsoft FinOps Toolkit reports |

## Intelligence

| Document | Covers |
|---|---|
| [FLUX-INTELLIGENCE.md](FLUX-INTELLIGENCE.md) | **Ask Flux**: the 20-tool governed catalog, the mutation boundary, provider configuration (DeepSeek / OpenRouter / Azure AI Foundry), output controls, retention, performance accounting, and known limitations |
| [MCP-ENDPOINT.md](MCP-ENDPOINT.md) | **`POST /mcp`**: the read-only MCP endpoint for external AI agents — protocol, bearer-token auth and enablement (`FLUX_MCP_ENABLED`, `FLUX_MCP_TOKEN`, the Easy Auth path exclusion), the semantic four plus the governed tools, how the HATS platform fronts it with its own `dev-aiops-mcp-flux-westus3-ca` server (seven tools, token off the agent runtime), token rotation, and the seam for moving the reads out of the Flux process |
| [FLUX-ANALYST.md](FLUX-ANALYST.md) | **Flux Analyst (draft)**: proactive, scheduled playbooks that file evidence-linked work products into a human review queue — 21 features across Inform/Optimize/Operate, route-allowlisted `flux-analyst-mi`, phased rollout (P1 needs no new Azure surface) |

## Operations

| Document | Covers |
|---|---|
| [VIRTUAL-TAGS.md](VIRTUAL-TAGS.md) | Virtual tag rules, imports, and provenance |
| `50 - Procedures/Flux - Public GitHub Sanitization.md` (vault) | Allowlist sanitization + `GITHUB_TOKEN` in Infisical for `admbe/FluxOp` — synced 2026-08-25 `60d6a54`→`541c510` |
| [DEV-LAB.md](DEV-LAB.md) | The Tilt lab loop: Flux in a lab-cluster namespace on a synthetic estate (`scripts/lab_seed.py`), offline, with file sync, uvicorn reload, Vite HMR and the CI checks run in the pod |
| [FEATURE-IDEAS.md](FEATURE-IDEAS.md) | Lightweight inbox for new feature requests/ideas (Inbox → Accepted → Shipped) |
