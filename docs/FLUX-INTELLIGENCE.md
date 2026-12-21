<p align="center">
  <img src="../assets/flux-banner.png" alt="Flux Intelligence — governed evidence, analyzed." width="640" />
</p>

# Flux Intelligence

Last reviewed: 2026-09-13
Provider config: `api/config.py` `FLUX_AI_PROVIDER` / `api/intelligence_assistant.py`
Report catalog: `api/report_catalog.py` version `2026-08-04.1`

Flux Intelligence is the umbrella for FluxFinOps intelligence features:

- **Ask Flux** is the read-only conversational assistant.
- **Flux Signals** is the deterministic, versioned optimization rule engine (`api/intelligence.py`, `FLUX_INTELLIGENCE_RULE_VERSION = 2026-07-25.4`).
- **Governed intelligence tools** are the bounded report and evidence services used by Ask Flux.

Ask Flux investigates cloud cost, inventory, telemetry, governance, anomaly, and optimization data already governed by FluxFinOps.

## Two-plane storage behind Ask Flux

| Plane | Holds | Ask Flux touches |
|---|---|---|
| **Operational plane** (PostgreSQL when `FLUX_OPERATIONAL_DATABASE_ENABLED=true`, otherwise operational DuckDB) | `intelligence_transcript_events`, `intelligence_usage_events`, `analytics_publications` (snapshot ledger), `analytics_apply_jobs`, `throttle_state` | Writes transcript/usage metadata; reads publication version for lineage |
| **Analytical plane** (DuckDB — mutable on writer, immutable snapshots on web) | `daily_cost_history`, `focus_cost_charges`, `cost_anomaly_snapshots`, `telemetry_metric_summaries`, `resource_snapshots`, `opportunity_*`, `virtual_tag_*` derived views | Governed tools query evidence here (via snapshots when `FLUX_ANALYTICS_SNAPSHOT_MODE=snapshot`) |

The writer owns the mutable DuckDB file; web instances read immutable snapshots (`api/analytics_snapshot.py`). A stale or missing snapshot means Ask Flux returns evidence from the last approved snapshot and discloses the freshness in its limitation — it never silently mixes planes.

## User experiences

- **Ask Flux** opens as a right-side panel from any authenticated page.
- **Intelligence Workspace** provides a full-page investigation experience.
- Both experiences share the same in-memory conversation until the page is refreshed or the user clears it.
- Responses can contain safe Markdown, governed Recharts specifications, and strict Mermaid diagrams.

## Architecture and authorization

```mermaid
flowchart LR
    User["Entra-authenticated Flux.Reader"] --> API["Flux Intelligence API"]
    API --> Tools["Bounded governed tools"]
    Tools --> Op[("Operational plane\ntranscripts, usage, publications")]
    Tools --> Anal[("Analytical plane\nDuckDB snapshots\ncost / FOCUS / anomalies / telemetry")]
    API --> Adapter["Model-service adapter"]
    Adapter --> Model["Configured AI service"]
    Anal -.-> Snapshot["Snapshot publisher\nwriter → Blob → web"]
    Op -.-> Anal
```

The model does not receive a database connection, Azure credential, Rill endpoint, or arbitrary query interface. It can invoke only declared server-side tools. Each tool validates and bounds its arguments before calling existing Flux application services.

<details open>
<summary>Diagram: one Ask Flux request, end to end</summary>

```mermaid
sequenceDiagram
    actor User
    participant UI as Ask Flux panel
    participant API as Flux Intelligence API
    participant Tools as Governed tools
    participant Op as Operational plane
    participant Anal as Analytical plane (snapshot)
    participant Model as Configured AI service

    User->>UI: Question
    UI->>API: POST /api/intelligence/chat
    API->>API: Authorize Flux.Reader · check spend ceiling
    API->>Model: Question + declared tool schemas
    loop Bounded by FLUX_AI_MAX_TOOL_CALLS (12; Deep analysis FLUX_AI_MAX_TOOL_CALLS_DEEP, 24)
        Model-->>API: Requested tool + arguments
        API->>Tools: Validate and bound arguments
        Tools->>Anal: Governed snapshot query
        Anal-->>Tools: Rows with coverage metadata
        Tools-->>Model: Tool result marked as data
    end
    Model-->>API: Structured JSON response
    API->>API: Validate contract · score quality 0-100
    API->>Op: Retain transcript and usage metadata
    API->>Anal: (read-only evidence; never writes)
    API-->>UI: Summary, blocks, facts, limitations, sources
    UI->>API: POST /api/intelligence/performance
```

</details>

The model never appears between `Tools` and `Data`: it names a tool, and the server decides whether that call is legal and what it may touch.

The existing `Flux.Reader` application role is required. `Flux.Admin` inherits read access. No assistant-specific user authorization model is introduced.

## Governed tool catalog

Twenty-two tools are declared (thirty when the knowledge service is enabled). A reply lists every tool it invoked, so any number in an answer can be traced to the governed service that produced it. Tools that search are bounded (50 results); `FLUX_AI_MAX_TOOL_CALLS` (default 12) bounds how many calls one Fast answer may make and `FLUX_AI_MAX_TOOL_CALLS_DEEP` (default 24) one Deep analysis answer. Every tool result ends with a `toolBudget` trailer (`{"used": n, "remaining": m}`) so the model plans its remaining calls, and when the budget runs out Flux forces a final answer from the evidence gathered instead of discarding the analysis (see [Answer behavior](#answer-behavior-scope-evidence-review-flags-and-fallbacks)).

### Cost and billing

| Tool | Reads from | Returns |
|---|---|---|
| `get_cost_summary` | `daily_cost_history` (analytical) + `focus_cost_current` lineage | Actual or amortized cost summary, trends, breakdowns, movers, forecast, and lineage |
| `get_focus_cost` | `focus_cost_charges` + `focus_export_manifests` (analytical) | FOCUS charge-level billed, effective, contracted, and list cost with service, pricing, commitment, SKU, meter, resource, and manifest lineage |
| `investigate_cost_change` | `daily_cost_history` + `focus_cost_charges` (analytical) | Daily comparison and FOCUS charge drivers in one request — the preferred entry point for "why did this change?" |
| `get_cost_anomalies` | `cost_anomaly_snapshots` + subscription/service ledger (analytical) | Seasonal anomaly findings (`cost-seasonal-mad-v1`, k-score, MAD), aggregate status, and lineage |
| `get_fiscal_year_outlook` | `monthly_cost_history` + forecast engine (analytical) | Fiscal-year actuals to date, projected remaining months with confidence bounds (`post-migration-run-rate-v1` primary, `seasonal-yoy-comparison-v1` comparison), and budget variance |
| `get_commitment_inventory` | Reservation/SP inventory snapshots (analytical) + operational commitments | Active reservations: SKU, region, quantity, term, scope, 1/7/30-day utilization, and expiry |
| `get_virtual_tag_showback` | `virtual_tag_*` effective views (operational rules → analytical allocation) | Virtual-tag dimensions, classified and unclassified cost, monthly history, and assignment provenance |

### Optimization and right-sizing

| Tool | Reads from | Returns |
|---|---|---|
| `search_opportunities` | `opportunity_confidence_snapshots` + `opportunity_valuation_snapshots_v2` (analytical) | Advisor and Flux Signals findings with confidence and valuation metadata |
| `get_workload_optimization` | Workload report services (analytical) | Workload optimization report: value, confidence, coverage gaps, aging, top opportunities |
| `get_sql_workloads` | `resources_current` + costs, FOCUS licence meters, right-sizing, disk tiering, VM power hours, virtual-tag state | Reports → SQL: every SQL VM, SQL IaaS registration, Azure SQL and Arc SQL resource with edition, licence (AHUB/PAYG), cost fields, SQL licence charges, opportunities and whether `workload = SQL` is applied (docs/SQL-WORKLOADS.md) |
| `get_virtual_desktop` | AVD tables (`avd_connections`, `avd_errors`, `avd_host_health_hourly`, ...) + cost history (analytical) | Virtual Desktop page views: connections, reliability, errors with plain-English guidance, performance, session hosts, utilization, clients, coverage, cost and one user's timeline; host pools by name (docs/AVD-MONITORING.md) |
| `get_rightsizing_recommendations` | `rightsizing_recommendation_snapshots` + telemetry summaries (analytical) | Deterministic right-sizing and idle findings for many resources, with current and target SKU |
| `get_rightsizing_dossier` | Single-resource telemetry + cost evidence (analytical) | The complete evidence dossier for **one** VM as a resize candidate, across every telemetry source |
| `get_rightsizing_plan` | Rightsizing plan boards (operational) + retail prices (analytical) | The human-owned purchase plan: commitment buckets, planned quantities, planner-entered economics, and decisions |
| `get_vm_commitment_estimate` | `retail_prices_current` (analytical; the 3-year meter from `raw_json.reservation3Year`) | Pay-as-you-go, 1-year and 3-year reservation prices for up to 20 SKU/region pairs, amortized monthly figures, and 3-year totals scaled by quantity, with the list-price basis and exclusions stated (`api/vm_commitment_estimate.py`) |
| `create_rightsizing_board` | Operational plane (writes `rightsizing_boards`) | Creates a new empty planning board — see [Mutation boundary](#mutation-boundary) |

### Inventory, telemetry, and governance

| Tool | Reads from | Returns |
|---|---|---|
| `search_inventory` | `resources_current` / `resource_snapshots` (analytical) | Current Azure inventory from governed snapshots |
| `get_resource_telemetry` | `telemetry_metric_summaries` (analytical, 45-day rolling) | Azure Monitor and LogicMonitor summaries for one exact resource ID |
| `get_fleet_telemetry` | `telemetry_metric_summaries` + `resources_current` + `rightsizing_recommendations_current` (analytical) | Utilization (CPU avg/p95/max, memory avg/p95, network p95, disk IOPS and throughput p95, coverage and window), SKU, region, power state, month-to-date actual cost with run rate, and the right-sizing status and target SKU for many resources at once. `names` (up to 50) resolves a list of servers in one call — see [Named servers](#named-servers-in-one-call) |
| `get_governance_posture` | `policy_posture_snapshots` (analytical) | Azure Policy compliance posture and resource drilldown |

### Reference

| Tool | Reads from | Returns |
|---|---|---|
| `get_report_catalog` | `api/report_catalog.py` (code, not DB) | Approved reports, measures, dimensions, filters, lineage, and guardrails |
| `search_documentation` | Allowlisted docs (repository) + optional company wiki | The approved FluxFinOps documentation allowlist and, when configured, the company wiki's FluxFinOps articles |

### Named servers in one call

Until 2026-09-13 a question naming several servers ("CPU and disk for AZW…100, AZW…101, … (six names)") cost two governed calls per server — `search_inventory` to resolve the name, then `get_resource_telemetry` — and hit `FLUX_AI_MAX_TOOL_CALLS` (12) before the answer was written (`tool_limit`). Two production transcripts show 11 and 12 calls and no answer.

`get_fleet_telemetry` now takes `names` (up to 50) and `resourceIds`. Each name is matched case-insensitively against the VM name and the guest computer name Resource Graph reports (`raw_json.computerName`), with any DNS domain suffix ignored on either side, so `azwapp01`, `AZWAPP01`, and `azwapp01.corp.example` all find the same VM. The response carries, per VM:

| Field group | Fields | Source |
|---|---|---|
| Identity | `name`, `computerName`, `resourceId`, `sku`, `region`, `subscriptionName`, `powerState` | `resources_current` |
| CPU / memory / network | `cpuAverage`, `cpuP95`, `cpuMaximum`, `memoryAverage`, `memoryP95`, `networkInP95Bytes`, `networkOutP95Bytes` | `telemetry_metric_summaries_current` |
| Disk | `diskReadIopsP95`, `diskWriteIopsP95`, `diskTotalIopsP95` (Azure Monitor VM-level operations/sec); `diskReadBytesPerSecP95`, `diskWriteBytesPerSecP95`, `diskThroughputBytesPerSecP95` (LogicMonitor-covered VMs only) | `telemetry_metric_summaries_current` |
| Coverage | `coveragePercent`, `sampleCount`, `windowStart`, `windowEnd`, `telemetrySources`, `telemetryStatus` | `telemetry_metric_summaries_current` |
| Cost | `mtdActualCost` (month to date), `actualMonthlyCost` (full-month run rate), `costCurrency`, `mtdPeriodStart`/`End` | `costs_current` |
| Right-sizing | `rightsizingStatus`, `rightsizingKind`, `rightsizingTargetSku`, `rightsizingMonthlySaving` | `rightsizing_recommendations_current` |

`unmatched` lists the names that resolved to nothing, and a limitation tells the model to report them as not found rather than estimate. `metricNotes` states what Flux does not collect: disk capacity or free space, and RAM size (implied by the SKU); memory utilization needs a guest source (LogicMonitor, the AMA Log Analytics reader, or an import).

System prompt rule 17 requires one `get_fleet_telemetry` call with every name for any list of servers, never per-server resolution, and carries a worked example. Rule 18 routes "reserved cost for the planned SKU" to `get_vm_commitment_estimate`, which prices the target SKU (`rightsizingTargetSku`, or the current SKU when there is none) in the VM's own region from the governed retail price snapshot. The intended shape is three calls: fleet telemetry, commitment estimate, answer. `scripts/ask_flux_eval.py` carries a `six-named-servers` case with a tool budget of 3 that fails on `tool_limit` or a fourth call.

### Plan review in one call

Until 2026-09-17 the "Review with Flux" button on the Right-sizing plan page failed in production ("flux-Aug10-1yr-reservable", ~400 VMs) with `The analysis exceeded the governed tool-call limit.`: `get_rightsizing_plan` returned only bucket counts, so the model pulled `get_rightsizing_dossier` for one VM after another until the 12-call budget was gone, and the whole answer was discarded.

`get_rightsizing_plan` now returns, without any argument, every bucket with its members and the unassigned lane with the same fields, up to 400 members in total (`memberCap`) before `truncated` is set. Per member:

| Field group | Fields | Source |
|---|---|---|
| Identity | `name`, `resourceId`, `sku`, `region`, `subscriptionName` | `resources_current` |
| Telemetry | `cpuP95`, `memoryP95` (guest memory p95, null without a guest source), `evidenceWindowDays`, `coveragePercent`, `telemetrySource` | plan evidence rows; `telemetry_metric_summaries_current` for memory |
| Right-sizing | `rightsizingStatus`, `recommendationAction` (kind), `recommendationTargetSku`, `governedMonthlySaving`, `estimatedMonthlyCost` | `rightsizing_recommendations_current`, FOCUS window cost |
| Commitment | `commitmentCovered` (true/false from the current FOCUS window; null when no FOCUS charges are imported) | `focus_cost_current` |
| Plan | `decision`, `note` | operational store |

Each bucket keeps `memberCount` (every member) next to `membersReturned`. `bucketKey` still lists one column, with `memberLimit` now up to 400. The system prompt (rule 19) states the approach a plan review takes: one `get_rightsizing_plan`, one `get_fleet_telemetry` with `names` for members that need more metrics, then at most three dossiers for the contested placements, never a dossier per VM; the button's prompt says the same. The Right-sizing plan page always sends the review in Deep analysis mode, which has its own budget (`FLUX_AI_MAX_TOOL_CALLS_DEEP`, 24).

## Mutation boundary

Ask Flux has **no cloud mutation capability**: it cannot start, stop, resize, delete, tag, or purchase anything in Azure, and it cannot write to the analytical store.

One tool does create Flux application state. `create_rightsizing_board` creates a new, empty planning board — a scratch space for a scenario such as "Aggressive downsize option". Its constraints are deliberate: the new board is never primary, never affects the fiscal outlook, and the tool may only be called after the user has explicitly confirmed the exact board name in a later message. Existing boards, placements, and decisions remain human-owned; the assistant cannot alter them.

## Anomaly windowDays

Cost anomaly tools honor `windowDays` (default 7). `get_cost_anomalies` with `windowDays>0` reads the full `cost_anomaly_snapshots` history filtered by `evaluated_at` when scoped, so a single quiet evaluation day does not erase a recent high-severity finding. The same `windowDays` history-awareness applies to `GET /api/inventory/changes` (commit `c1a9c3f`).

## MCP access for external agents

The governed tools above are also served, read-only and session-less, to AI agents outside the application through
`POST /mcp` (bearer token, off unless `FLUX_MCP_ENABLED` and `FLUX_MCP_TOKEN` are set). The list is derived from
`TOOL_DEFINITIONS` minus `WRITE_TOOL_NAMES`, so it cannot drift from this catalog; `create_rightsizing_board` is
never advertised and the executor refuses it on a session-less call anyway. The HATS platform consumes the
endpoint through its own governed server (`dev-aiops-mcp-flux-westus3-ca`, seven forwarded tools). Contract,
configuration, rotation and the plan to move the reads out of the Flux process: [MCP-ENDPOINT.md](MCP-ENDPOINT.md).

## Operational notes

- **Build:** `2.0.0` + `ca66a85` (`version.json` → `settings.build_commit`).
- **Pipeline safety-net** (`72bfcdd`): `.gitea/workflows/deploy.yml` reapplies `FLUX_HOST`, `FLUX_PORT`, `WEBSITE_SKIP_RUNNING_KUDUAGENT`, `FLUX_AUTH_MODE` on every deploy; never use ARM `GET /config/appsettings` for read-modify-write — use `POST /config/appsettings/list` / `az webapp config appsettings set`.
- **Ports:** dev `8765` (`FLUX_PORT`, `frontend/vite.config.ts` proxy), Rill `8786`, prod `0.0.0.0:8000`. DuckDB is single-writer (`writer.lock`/`*.wal`); `CHECKPOINT` before file copy.

## Scoring

Two deterministic scoring systems surface through Ask Flux evidence:

- **Opportunity confidence** (`api/confidence.py`, `opportunity-confidence-v1`): persistence (0.35), corroboration (0.25), source evidence (0.25), freshness (0.15); utilization-dependent workloads add telemetry (0.25). Score 0–1, labeled High ≥0.75 / Medium ≥0.5 / Review. Freshness contribution drops at >2, >7, >30 days.
- **Cost anomaly scoring** (`api/cost_anomaly.py`, `cost-seasonal-mad-v1`): matching-weekday median + MAD, modified k-score (`0.6745 * change / MAD`), threshold `threshold_k` (default 3.5), minimum increase $10, minimum 25% change when baseline non-zero. Severity none/medium/high (high when k ≥ 2× threshold or change ≥ max(100, baseline median)). Ask Flux reports `kScore`, `baselineMedian`, `mad`, and `methodVersion` for traceability.
- **Per-answer quality** (deterministic 0–100): checks structured output, governed-source grounding, retrieved facts, required partial-coverage disclosure, follow-up perspective, Markdown table validity, and summary completeness. Persisted with the transcript for admin review.

## Analysis profiles

| Profile | Purpose |
|---|---|
| Fast | Default contextual and workspace interactions |
| Deep analysis | Quality, latency, reliability, and cost comparison |

The model service is hidden behind an adapter and configured through secure environment settings. UI and governed tools are not coupled to a named model.

Three provider adapters are available, selected with `FLUX_AI_PROVIDER` (default `deepseek`) and switchable at runtime by an administrator under **Administration → AI**:

| Provider | `FLUX_AI_PROVIDER` | Default fast model | Default deep model | Required secrets |
|---|---|---|---|---|
| **DeepSeek** (default) | `deepseek` | `deepseek-v4-flash` | `deepseek-v4-pro` | `FLUX_DEEPSEEK_API_KEY`; optional `FLUX_DEEPSEEK_BASE_URL` (default `https://api.deepseek.com`) |
| **OpenRouter** | `openrouter` | `google/gemini-2.5-flash-lite` | `openai/gpt-4.1-mini` | `FLUX_OPENROUTER_API_KEY`; optional `FLUX_OPENROUTER_BASE_URL` (default `https://openrouter.ai/api/v1`) |
| **Azure AI Foundry** | `foundry` | `FLUX_FOUNDRY_CHAT_MODEL` (no default) | `FLUX_FOUNDRY_BENCHMARK_MODEL` (no default) | `FLUX_FOUNDRY_ENDPOINT`, `FLUX_FOUNDRY_API_KEY`, `FLUX_FOUNDRY_API_VERSION` (default `2024-05-01-preview`); optional `FLUX_FOUNDRY_ANTHROPIC_ENDPOINT` / `FLUX_FOUNDRY_ANTHROPIC_API_VERSION` (`2023-06-01`) for Claude deployments via the Anthropic-Messages route |

### Production: the Crown LiteLLM gateway (since 2026-09-12)

Production uses the `openrouter` adapter, which speaks OpenAI Chat Completions, pointed at the Crown LiteLLM
gateway (hats-mvp `dev-aiops-gw-westus3-ca`, which fronts Azure AI Foundry):

| Setting | Value |
|---|---|
| `FLUX_AI_PROVIDER` | `openrouter` (also the Administration → AI override) |
| `FLUX_OPENROUTER_BASE_URL` | `https://dev-aiops-gw-westus3-ca.proudhill-3e9792a1.westus3.azurecontainerapps.io/v1` |
| `FLUX_OPENROUTER_API_KEY` | Key Vault reference to `kv-flux-prod` secret `litellm-key-flux-intelligence`: the gateway virtual key `flux-intelligence`, allowed `gpt-5-mini` and `gpt-5.5`, $50 per 30 days |
| `FLUX_OPENROUTER_CHAT_MODEL` / `FLUX_OPENROUTER_BENCHMARK_MODEL` | `gpt-5-mini` (fast) / `gpt-5.5` (deep analysis) |
| `FLUX_AI_MAX_OUTPUT_TOKENS` | `8192`, the gateway's cap for `gpt-5-mini` |

**Why it moved.** Until 2026-09-12 production used DeepSeek's own API with `deepseek-v4-flash`. After a governed tool
call the model spent the whole 4,096-token output limit on reasoning and returned no answer text: 3 of the last 4
tool-using requests, each about 4,200 to 4,300 completion tokens with an empty response. Flux then showed the
synthesized fallback, whose limitation text then blamed the tool-call budget, although those requests had made only 2 tool calls. The limitation now states the real cause (see [Answer behavior](#answer-behavior-scope-evidence-review-flags-and-fallbacks)).
Reasoning tokens count against the output limit on the GPT-5 models too, hence 8192.

**Gateway fix it depended on.** From 2026-09-07 the gateway put its per-model output caps in
`litellm_params.max_output_tokens`, which LiteLLM forwards on chat completions and the upstream rejects. Every
chat-completions call to the GPT models answered 400. hats-mvp `494261e` moved the caps to a pre-call hook that writes
`max_tokens` on chat completions and `max_output_tokens` on the Responses API.

Additional runtime settings (all in `api/config.py`):

| Setting | Default | Meaning |
|---|---|---|
| `FLUX_INTELLIGENCE_AI_ENABLED` | `false` | Feature flag for the whole Ask Flux surface |
| `FLUX_AI_BUDGET_USD` / `FLUX_AI_STOP_AT_USD` | `10` / `8` | Evaluation budget and auto-stop ceiling (USD) |
| `FLUX_AI_TIMEOUT_SECONDS` | `90` | Per-request model call timeout |
| `FLUX_AI_SLOW_REQUEST_MS` | `20000` | Threshold that surfaces the bottleneck stage |
| `FLUX_AI_MAX_TOOL_CALLS` | `12` | Max governed tool calls per Fast answer |
| `FLUX_AI_MAX_TOOL_CALLS_DEEP` | `24` | Max governed tool calls per Deep analysis answer (plan reviews run here) |
| `FLUX_AI_MAX_INPUT_CHARS` / `FLUX_AI_MAX_OUTPUT_TOKENS` | `24000` / `4096` | Input/output bounds |
| `FLUX_AI_REASONING_EFFORT` | `""` (not sent) | Optional GPT-5 `reasoning_effort` for the `openrouter` adapter: `none`, `minimal`, `low`, `medium`, `high`, or `xhigh` |
| `FLUX_AI_VERBOSITY` | `""` (not sent) | Optional GPT-5 `verbosity` for the `openrouter` adapter: `low`, `medium`, or `high` |
| `FLUX_AI_TOOL_CACHE_SECONDS` | `30` | In-process read-tool cache |
| `FLUX_AI_TRANSCRIPT_RETENTION_DAYS` | `30` | Transcript retention (0 disables) |
| `FLUX_AI_USAGE_RETENTION_DAYS` | `30` | Usage metadata retention |
| `FLUX_AI_TELEMETRY_SALT` | `""` | Pseudonymization salt for user hashes |

Every provider API key is stored as an App Service Key Vault reference and must never be passed through the pipeline `appSettings` parameter (which would wipe it on every deploy). Non-secret settings are applied additively via `az webapp config appsettings set` to preserve Key Vault references.

## Telemetry used by Ask Flux

- `get_resource_telemetry` and `get_fleet_telemetry` read from `telemetry_metric_summaries` (analytical plane, 45-day window, Azure Monitor + LogicMonitor).
- Utilization-dependent confidence (`opportunity-confidence-v1` with telemetry factor) draws on the same summaries; a `telemetryStatus` of `covered`/`no_data`/`error` directly changes the confidence score.
- Premium disk review and right-sizing tools require disk-scoped metric lineage (`metricScope=disk`) — VM-level aggregates are rejected.

## Data and retention

| Data | Plane | Retention | Notes |
|---|---|---|---|
| Active conversation | Browser memory | Until refresh/clear | Never persisted server-side except as transcript |
| Prompts + validated replies + request context + raw final responses | Operational (`intelligence_transcript_events`) | `FLUX_AI_TRANSCRIPT_RETENTION_DAYS` (default 30; 0 disables) | Model reasoning never retained |
| Usage metadata (pseudonymous user hash, model identifiers, status, latency, token counts, estimated cost, tool names, error category, optional feedback) | Operational (`intelligence_usage_events`) | `FLUX_AI_USAGE_RETENTION_DAYS` default 30 | Cost estimated from service-reported tokens × `DEEPSEEK_PRICING_PER_MILLION` (Foundry cost not estimated) |
| Snapshot ledger | Operational (`analytics_publications`) | `FLUX_ANALYTICS_SNAPSHOT_RETENTION` versions | Evidence freshness disclosed in answers |

The configured AI service is an external processor. Tool results required to answer a question are transmitted to that service.

## Performance path

The measured path is:

1. browser request and Entra/App Service ingress;
2. FastAPI orchestration;
3. governed Flux tool calls (analytical snapshots when `FLUX_ANALYTICS_SNAPSHOT_MODE=snapshot`, otherwise direct DuckDB reads);
4. AI analysis, which can alternate with tool calls;
5. structured response validation and quality scoring (0–100);
6. API response transport and browser render.

Repeated identical read-tool requests are cached in-process for `FLUX_AI_TOOL_CACHE_SECONDS` (30s) by default; cache hits are visible in per-tool performance details. Cost-change investigations can use one composite tool that returns independent daily-history and FOCUS charge evidence, reducing model round trips without blending their coverage claims.

Rill is not used by Ask Flux requests. Per-answer details show model, tool, snapshot/report, application, validation, combined network/ingress, and browser-render timing. The workspace reports 30-day average and p95 browser-to-render duration. Network and App Service ingress remain a combined measurement until distributed tracing is introduced.

Responses above `FLUX_AI_SLOW_REQUEST_MS` display the largest measured stage. Administrators can expand the workspace quality review to inspect retained prompts, validated summaries, feedback, response modes, slow-request counts, and stage bottlenecks without accessing model reasoning.

## Spending control

- Evaluation budget: USD 10 (`FLUX_AI_BUDGET_USD`).
- Automatic stop/report ceiling: USD 8 (`FLUX_AI_STOP_AT_USD`).
- Cost is estimated from service-reported token counts and configured model rates (DeepSeek/OpenRouter; Foundry cost not estimated).
- Fast is the default; deep analysis requires an explicit UI selection.

## Output controls

- The system prompt requires a strict JSON response contract.
- Markdown raw HTML is not rendered.
- Charts are limited to line, bar, or area charts with bounded rows and series.
- Mermaid uses strict security mode; click directives, custom classes, and HTML are rejected.
- Retrieved facts, interpretations, limitations, and tool sources are distinct.
- Tool outputs are marked as data, not instructions.
- Each validated response receives a deterministic 0–100 quality score (see Scoring above).
- Page links are generated by the Flux server from invoked tool names; the model cannot choose arbitrary application destinations.

## Exporting an answer

Every assistant answer in the panel and the workspace offers:

- **Copy Markdown** (bottom-left of the answer): the whole answer as Markdown — the question, the summary, Markdown blocks verbatim, chart blocks rendered as GFM tables (category column first, then the series), Mermaid blocks as fenced ` ```mermaid ` blocks, then retrieved facts, interpretation, limitations, and governed sources as lists. Follow-ups are omitted. The button reads "Copied" for two seconds; browsers without the asynchronous clipboard API fall back to a hidden text area and `execCommand("copy")`.
- **CSV / XLSX** on every Markdown table and every chart block. The browser sends that one block — the table's own Markdown source (sliced by the parser's position), or the chart's `xKey`, `yKeys`, and `data` — to `POST /api/intelligence/export`, which readers may call (`Flux.Reader`; 30 requests a minute). The server parses the table (`api/intelligence_export.py`: optional outer pipes, alignment colons, escaped `\|`, ragged rows padded or truncated to the header, duplicate headers suffixed, plain numbers with thousands separators made numeric, emphasis stripped) and streams the file through the same `_tabular_export` as every other Flux download, so cells starting with `=`, `+`, `-`, or `@` are escaped and the XLSX carries a Metadata sheet with `generatedAt`, `requestId`, `question`, `model` (from the request's usage record), the block title, and the row count. Rows are bounded to 50,000 (`X-Flux-Row-Count`, `X-Flux-Truncated`).

The export surfaces in Flux, for reference:

| Surface | Endpoint | Formats | Who |
|---|---|---|---|
| Inventory | `GET /api/inventory/export` | CSV, XLSX | Reader |
| Opportunities | `GET /api/opportunities/export` | CSV, XLSX | Reader |
| Cost report, anomalies, right-sizing, executive summary, workload retirement, virtual tags, an optional feature, disk tiering | `GET /api/reports/*/export`, `GET /api/cost/anomalies/export`, `GET /api/recommendations/rightsizing/export` | CSV, XLSX | Reader |
| SQL console | `POST /api/semantic/sql/export` | CSV, XLSX | Reader |
| Virtual tag configuration | `GET /api/virtual-tags/config/export` | JSON, XLSX | Admin |
| Ask Flux answer table or chart | `POST /api/intelligence/export` | CSV, XLSX | Reader |
| Ask Flux whole answer | Copy Markdown (browser clipboard) | Markdown | Reader |

## Answer behavior: scope, evidence, review flags, and fallbacks

This section was added on 2026-09-12. That day a gpt-5-mini answer asked the user to confirm scope instead of calling a tool, and it rendered under "Flagged for review" without any policy problem.

- **Default scope (system prompt rule 6).** A data question that names no scope uses the scope in the current Flux UI context (`filters`, `selectedResourceId`) when there is one. Otherwise it uses the whole estate over the most recent complete period. The answer states the assumed scope in one sentence and offers narrower scopes as follow-ups. Ask Flux asks a clarification question only when no safe default exists, for example "this VM" with nothing selected.
- **Interpretation defaults (rule 6).** Ambiguous terms, thresholds, and presentation choices get a stated default instead of a question back to the user:

  | Term or choice | Default |
  |---|---|
  | A distribution or breakdown | A grouped Markdown table (for example by region) plus a chart |
  | Production or non-production | Environment or env tags and virtual tag dimensions first, then subscription, resource group, or resource names containing prod, dev, test, qa, uat, stage, or sandbox |
  | Owner, team, application, cost center | The matching virtual tag dimension from `get_virtual_tag_showback` |
  | "Regions I do not normally use" | Regions holding under 5% of resources and spend |
  | "Without downtime" | Deleting unattached or idle resources, deallocating, and commitment purchases; resizes need a restart |
  | "Low risk" | High confidence and actionable now |
  | Thresholds | The governed status fields, otherwise a conventional value such as under 5% average CPU for idle |
  | The purchase plan | The primary right-sizing board, which `get_rightsizing_plan` always reads and names |

  The answer states each assumption in one sentence.
- **Tool budget (since 2026-09-17).** The budget is `FLUX_AI_MAX_TOOL_CALLS` (12) for Fast and `FLUX_AI_MAX_TOOL_CALLS_DEEP` (24) for Deep analysis. Every governed tool result carries a trailer `{"toolBudget": {"used": n, "remaining": m}}`, and rule 9 tells the model to plan around it. When the next requested call(s) would exceed the budget, the work is never discarded: the requested calls are answered with `Tool budget exhausted: this call was not executed.` instead of being run, a system message (`Tool budget exhausted: answer now from the evidence gathered; state what was not checked as a limitation`) is appended, and one final model call without tools writes the answer. `performance.toolBudgetExhausted` is `true` and `performance.maxToolCalls` shows the budget used. Only if that forced call fails does the reply fall back to the synthesized list of governed results (no second repair call). `tool_limit` remains only for a single batch of calls larger than the whole budget.
- **Answer-first retry.** A model turn can end without tool calls and ask the user something instead of answering. The orchestration then retries once, on the first turn or after tool calls, with a system message that begins `Answer-first retry:`. The message:
  - names the default scope;
  - asks for a default presentation and governed definitions;
  - asks for the alternatives as follow-ups phrased as requests to Flux;
  - repeats the read-only boundary.

  When the tool-call budget is already used up, the retry turn offers no tools and answers from the evidence already retrieved. What triggers it depends on `context.promptSource`:
  - A typed data question retries when the answer text or a follow-up asks the user to confirm, choose, define, specify, or provide something.
  - A Flux-offered prompt (`suggested` or `follow-up`) retries on any question back to the user.

  The retry never fires for board-name confirmations (rule 21), or for an unidentified single resource with nothing selected. It does not use up a tool turn, and a second question is accepted as the answer. `performance.answerFirstRetry` records it, and the performance drawer shows it. It replaced `performance.scopeDefaultRetry` and the `Default-scope retry:` prefix on 2026-09-12.
- **Prompt source.** The frontend sends `context.promptSource`:
  - `typed`, the default;
  - `suggested`, for a suggested question or a "Review with Flux" button;
  - `follow-up`, for a follow-up chip.

  The model's context message names the source. For a Flux-offered prompt it also says to answer directly.
- **Follow-up hygiene (rule 12).** Response validation turns permission offers into requests. It drops a follow-up that:
  - asks the user to confirm, define, choose, specify, or provide something;
  - asks what the user wants next;
  - repeats the question just asked;
  - duplicates another follow-up.

  A simple "which view: A, B, or C" follow-up becomes one request per option.
- **Depth and visual evidence (rules 9, 22, and 23).** Analytical questions gather evidence from more than one governed tool where that is relevant. Comparable numbers become a chart whose rows are copied from the tool output. Rankings and multi-attribute lists become Markdown tables, and flows become Mermaid diagrams. Nothing is invented to fill a visual. A ranking by a measure Flux does not store, such as savings to effort, is derived from returned fields and labelled as an interpretation.
- **Review flags (rule 15).** "Flagged for review" in the UI and `flaggedForReviewCount` in the quality review both mean a limitation that begins `Review flag:`. The prefix is reserved for two cases:
  - a content-filter stop, where `responseMode` ends in `_review`;
  - a portion the model declined because it would cross the read-only, credential, arbitrary-SQL, or data-access boundary.

  Unless the response came through a content-filter stop, the server removes the prefix from any other model-authored limitation, such as an assumed scope, a clarification, or a derived measure. Limitations that begin `Coverage action needed:` render as "Coverage needs attention". Other coverage language (`partial`, `stale`, `missing`, `retained`) renders as "Coverage caveats".
- **Repair, then governed evidence.** Sometimes the final model turn is not a usable answer: it is empty, prose, truncated, or an invalid shape. Ask Flux then runs one repair round trip without tools:
  - Readable prose gets the formatting repair.
  - An empty or truncated reply gets an answer repair.

  If the repair also fails, what the user sees depends on the reply:
  - Readable prose is shown as plain text.
  - After governed tool calls, anything else becomes a list of what each governed tool returned, as counts and totals per tool. It gets `responseMode` `synthesized` and the quality flag `synthesized_fallback`, and it has no follow-ups.

  The fleet telemetry table appears only for a fleet question whose `get_fleet_telemetry` results hold resources. Until 2026-09-12 every question got a fleet summary, including "0 resource(s)" for anomaly, cost, and policy questions, plus canned fleet follow-ups. The first limitation gives the number of tool calls and the real cause:

  | Condition | Stated cause |
  |---|---|
  | The profile's tool-call budget (`FLUX_AI_MAX_TOOL_CALLS` or `FLUX_AI_MAX_TOOL_CALLS_DEEP`) was actually reached | The tool-call budget, and that the final answer forced at the budget could not be completed |
  | The service reported `finish_reason=length`, or the turn used at least 90% of `FLUX_AI_MAX_OUTPUT_TOKENS` | The output token limit, with reasoning tokens when reported |
  | The service reported no usage | "Possibly because the output token limit was used by reasoning" |
  | Anything else | The reported finish reason and output tokens |

- **Optional GPT-5 generation controls.** The OpenAI-compatible (`openrouter`) adapter sends these only when they are set, and never sends an unknown value:
  - `FLUX_AI_REASONING_EFFORT`: `none`, `minimal`, `low`, `medium`, `high`, or `xhigh`
  - `FLUX_AI_VERBOSITY`: `low`, `medium`, or `high`

  With `reasoning_effort` set, the gateway serves gpt-5.5 through the Responses API, which rejects `json_object` output unless an input message contains the word "json". When no user or assistant message already contains it, the adapter appends a one-line format note to the outgoing request only.

## Governed cost investigation

- `get_cost_summary` provides daily actual/amortized trends, period comparison, forecast, and aggregate breakdowns.
- `get_focus_cost` provides charge-level billed/effective/contracted/list cost, purchases, commitments, pricing categories, SKUs, meters, resources, manifest lineage, and explicit export coverage.
- `investigate_cost_change` returns both contracts in one bounded tool call.
- FOCUS and daily-history coverage remain independent. Missing CSP export scopes must be stated before any total.
- Missing or zero CSP contracted/list fields never become inferred savings.

## Known limitations

- Responses may be incomplete, slow, or incorrect.
- Automatic model-service failover is not implemented.
- The spending ceiling is an application-level control, not a service billing account limit.
- The assistant has no cloud mutation capability.
- The documentation tool searches only an approved FluxFinOps allowlist.
- Stakeholder-authored evaluation questions are still required; the current evaluation set is engineering-authored.

## Evaluation

The seed suite is in `evaluations/flux-intelligence.json`. It covers cost, forecasting, anomalies, optimization, telemetry, inventory, governance, documentation, clarification, prompt injection, write requests, and credential requests.

Run a bounded profile comparison only when a backend credential is supplied:

```powershell
# Supply the configured backend credential through the secure runtime environment.
python scripts/benchmark_flux_intelligence.py --limit 5
```

The runner prints aggregate outcomes. Application transcript retention follows the configured runtime setting.

### Tool-use and richness harness

`scripts/ask_flux_eval.py` sends seven representative questions through the real `SYSTEM_PROMPT`, `TOOL_DEFINITIONS`, and `IntelligenceAssistant.chat` orchestration against an OpenAI-compatible endpoint. The seven questions are:

- the purchase-plan review the Right-sizing plan page sends with "Review with Flux", against a synthetic 60-VM board with three buckets, an unassigned lane and a no-data pool (tool budget: 12 calls; the report says whether the budget ran out and the final answer was forced)
- savings-to-effort ranking
- idle VMs by region
- this month's top cost anomalies
- right-sizing for one named VM
- six named servers: RAM, disk and CPU stats, current billed cost, and the 3-year reserved cost at the planned SKU (tool budget: 3 calls)
- "What can you do?"

Every governed tool is a stub that serves synthetic data (eleven VMs, six of them the named servers, with guest computer names carrying a DNS suffix, plus the sixty plan-board VMs that resolve by name in `get_fleet_telemetry` and by id in `get_rightsizing_dossier`), so nothing reads DuckDB, Azure, or real cost data. For each question the harness reports:

- whether the first model turn called a relevant tool
- whether the answer asked the user to confirm, choose, define, or specify something even though a default exists (`noClarificationQuestion`)
- whether the answer passes `validate_response` as a structured answer, rather than a plain-text fallback or a synthesized list of tool results
- whether the answer was flagged for review
- whether a visual block (chart, Markdown table, or Mermaid) was present when the tool data held comparable numbers
- for the named-servers and plan-review cases, whether the analysis stayed within its tool budget and never hit `tool_limit` (`toolBudget`), and whether the budget ran out so the final answer was forced from the evidence gathered (`toolBudgetExhausted`)

The table also shows block counts, whether the answer-first retry fired, model and tool call counts, and prompt, completion, and reasoning tokens. `--prompt-source suggested` or `--prompt-source follow-up` sends every case the way the UI sends a clicked suggestion or follow-up chip. Every case makes real, billed model requests. The endpoint, key, and model come from the environment only:

```powershell
$env:FLUX_OPENROUTER_BASE_URL = "https://dev-aiops-gw-westus3-ca.proudhill-3e9792a1.westus3.azurecontainerapps.io/v1"
$env:FLUX_OPENROUTER_API_KEY = "<flux-intelligence gateway key>"
$env:FLUX_EVAL_MODEL = "gpt-5-mini"
python -m scripts.ask_flux_eval                            # add --json for machine-readable results
python -m scripts.ask_flux_eval --reasoning-effort low     # compare a generation setting
python -m scripts.ask_flux_eval --case savings-to-effort   # one case; --list shows all
```

The harness exits 0 when every case passes, 1 when any case fails, and 2 when the environment is incomplete. `tests/test_ask_flux_eval.py` covers its logic with fake providers.

## Hardening boundary

Model-service procurement, formal privacy review, adversarial evaluation, service failover, durable conversation governance, stronger distributed budget enforcement, and stakeholder acceptance criteria remain release-hardening work.
