# Flux MCP endpoint — `POST /mcp`

Flux serves a read-only [Model Context Protocol](https://modelcontextprotocol.io/) endpoint so AI agents outside
the application can answer from the same governed evidence Ask Flux uses: the semantic layer and the governed
FinOps tools, never a database connection, an Azure credential or an arbitrary query interface. This page is the
contract for that endpoint, how to configure it on App Service, and how to put a narrower MCP server in front of it.

## What it is

| Aspect | Value |
|---|---|
| Route | `POST /mcp` (`api/main.py`, `mcp_endpoint`), rate-limited to 120 requests a minute per client address |
| Protocol | MCP streamable HTTP in its stateless JSON form: the client POSTs one JSON-RPC 2.0 message, the server answers `application/json`. No session, no SSE stream. Methods: `initialize` (protocol `2025-03-26`, server `flux-finops`), `ping`, `tools/list`, `tools/call`; notifications are acknowledged with HTTP 202 |
| Authentication | A bearer token Flux issues, compared in constant time; nothing else. The endpoint carries its own token because MCP clients cannot walk an Entra sign-in. `x-ms-client-principal` is not consulted on this path |
| Enablement | OFF unless both `FLUX_MCP_ENABLED=true` and `FLUX_MCP_TOKEN` are set (`api/config.py`); otherwise every call answers 404 "MCP is not enabled" |
| Implementation | Hand-rolled (no MCP SDK): the surface is four methods over read-only tools, and the App Service package vendors every production dependency, so the SDK's dependency tail was not worth the audit |
| Tests | `tests/test_mcp.py` (`McpEndpointTests`, `McpGovernedLaneTests`) |

### Tool surface

`tools/list` advertises two groups, and `tools/call` executes them with `session=None`, the reader surface:

- **The semantic four**, defined in `api/main.py` (`_MCP_TOOLS`): `semantic_catalog` (the governed models with
  dimensions, measures, availability and `dataThrough`), `semantic_query` (the engine behind every Flux dashboard:
  `model`, `measures` 1–8, `dimensions` ≤ 3, `filters` `{dimension: [values]}` ≤ 6 keys of ≤ 50 values, `grain`
  day|week|month with `start`/`end`, `limit` 1–5000; `api/models.py SemanticQueryRequest`), `semantic_sql` (one
  read-only SELECT over the `semantic_*` views, validated by `api/expert_explorer.py validate_expert_sql`:
  writes, DDL, file functions and ungoverned tables are rejected, rows are capped) and `source_freshness` (latest
  data date and completeness lag per model).
- **The governed FinOps tools** of Ask Flux (`_MCP_GOVERNED_TOOLS`), derived at import time from
  `api/intelligence_assistant.py TOOL_DEFINITIONS` so the two surfaces cannot drift, minus `WRITE_TOOL_NAMES`.
  The write tool (`create_rightsizing_board`) is filtered from the list, and the executor refuses it anyway on a
  session-less call: two independent barriers, because MCP has no Entra sign-in to check. The catalog is in
  [FLUX-INTELLIGENCE.md](FLUX-INTELLIGENCE.md#governed-tool-catalog); knowledge tools answer only while
  `FLUX_KNOWLEDGE_ENABLED` is on.

Results come back as one text content item holding JSON (`{"content":[{"type":"text","text":"..."}],
"isError":false}`). Governed refusals (an unknown measure, a rejected SQL statement, a pydantic bound) are tool
errors the model can read (`isError: true` with the refusal text), not transport failures. Every `tools/call`
is logged with the tool name and the client address, never the token.

## Production configuration

| Setting | Where | Notes |
|---|---|---|
| `FLUX_MCP_ENABLED=true` | App Service application settings | Standing configuration: the deploy workflow does not set or reapply it |
| `FLUX_MCP_TOKEN` | A Key Vault secret, referenced by the App Service | The token the endpoint compares against. Rotating it revokes every consumer at once |
| Easy Auth path exclusion for `/mcp` | App Service authentication settings (`excludedPaths`), like `/api/health` | Required: with App Service Authentication on, an unexcluded `/mcp` would redirect a bearer-token client to sign in. The deploy workflow deliberately does not manage this; keep it in the infrastructure definition |
| `FLUX_TRUST_EASYAUTH_HEADERS` | defaults to on under App Service | Unrelated to `/mcp`, which never reads the principal header; listed so nobody adds that dependency |
| `FLUX_DUCKDB_MEMORY_LIMIT` / `FLUX_DUCKDB_TEMP_DIRECTORY` | App Service application settings | Concurrent heavy reads (for example several `search_opportunities` calls at once) near the DuckDB memory limit spill to the temp directory. On App Service it must be a writable path under `/home/data`, or those calls fail with HTTP 500 |

### Verifying a deployment

1. Without a token, `POST /mcp` answers 401; with `FLUX_MCP_ENABLED` off it answers 404 "MCP is not enabled".
2. With the token, `initialize` returns server `flux-finops` and protocol `2025-03-26`.
3. `tools/list` returns the semantic four and the governed tools, and does not list `create_rightsizing_board`.
4. `tools/call` of `semantic_catalog` returns the governed models; no Entra sign-in is involved.
5. A request through the App Service hostname is not redirected to sign in (the Easy Auth exclusion is in place).

## Fronting `/mcp` with a narrower MCP server

A consuming platform can put its own read-only MCP server in front of this endpoint instead of handing `/mcp` and
its token to every agent. The pattern this endpoint is designed for:

- The fronting server holds the Flux bearer token (for example as a Key Vault reference on that one app); the
  agent runtime holds no Flux credential and reaches the fronting server through its own caller gate.
- It forwards an explicit allowlist of tools, each as one `tools/call` here, for example `semantic_catalog`,
  `source_freshness`, `semantic_query`, `semantic_sql`, `get_cost_summary`, `get_governance_posture` and
  `search_opportunities`. Its request primitive refuses any other name, so the other governed tools and the
  write tool have no code path from the agents. Widening the list is a reviewed change, never discovery.
- It mirrors `SemanticQueryRequest`'s bounds and refuses with this repository's wording before a request leaves
  its environment; row-caps results (JSON kept valid, `truncated: true`); passes refusal text through only when it
  is a governed refusal from Flux, and reports transport failures as fixed categories.
- It caps concurrent executions against `/mcp` across all of its callers (two is a safe value). Flux serves
  `/mcp` from the web process, and concurrent heavy reads compete for the same DuckDB memory limit.

### Rotating the token

1. Set the new value as the `FLUX_MCP_TOKEN` Key Vault secret and restart the App Service.
2. Set the same value wherever consumers hold it (the fronting server's vault, or each direct client). A Key Vault
   reference without a version is picked up on the consumer's next restart or revision.
3. Confirm with one `tools/list` through each consumer. A mismatch shows as HTTP 401 from `/mcp`.

## Later: moving the reads out of Flux

The analytical reads can eventually move out of the Flux process. The seam is already in place: a fronting server
keeps its tool names and payload shapes (`columns`/`rows`/`sql`/`rowCount` for the semantic engine, the governed
tools' JSON as Ask Flux returns it), and its request primitive is the one function to replace. In that "native"
mode the server would read Flux's published analytics snapshot (the immutable DuckDB file `SnapshotPublisher`
writes to private Blob storage, adopted today by the web process through `AnalyticsSnapshotManager`) with the
same semantic registry (`api/semantic_layer.py SEMANTIC_MODELS`). Nothing on the agent side changes. What that
move needs from this repository, when it is taken up:

- the semantic registry and `validate_expert_sql` as an importable package (or a vendored copy with a checksum),
  so the two servers cannot drift silently;
- read access to the snapshot container for the external server's identity (a storage data-plane role on that
  container only), and a published `dataThrough` to serve `source_freshness` without the Flux process;
- the governed FinOps tools (`get_cost_summary`, `get_governance_posture`, `search_opportunities`) either stay
  proxied to `/mcp` or are reimplemented over the snapshot; they read operational-plane state too
  (acknowledgements, boards), which the snapshot does not carry.

Until then `/mcp` stays the contract, and this page is where a change to it is recorded first.
