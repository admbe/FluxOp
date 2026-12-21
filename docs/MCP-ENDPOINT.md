# Flux MCP endpoint — `POST /mcp`

Flux serves a read-only [Model Context Protocol](https://modelcontextprotocol.io/) endpoint so AI agents outside
the application can answer from the same governed evidence Ask Flux uses: the semantic layer and the governed
FinOps tools, never a database connection, an Azure credential or an arbitrary query interface. This page is the
contract for that endpoint, how it is configured in production, and how the Contoso Agentic Tooling platform (HATS,
`owner/hats-mvp`) consumes it through its own governed MCP server.

## What it is

| Aspect | Value |
|---|---|
| Route | `POST /mcp` (`api/main.py`, `mcp_endpoint`), rate-limited to 120 requests a minute per client address |
| Protocol | MCP streamable HTTP in its stateless JSON form: the client POSTs one JSON-RPC 2.0 message, the server answers `application/json`. No session, no SSE stream. Methods: `initialize` (protocol `2025-03-26`, server `flux-finops`), `ping`, `tools/list`, `tools/call`; notifications are acknowledged with HTTP 202 |
| Authentication | A bearer token Flux issues, compared in constant time; nothing else. The endpoint carries its own token because MCP clients cannot walk an Entra sign-in. `x-ms-client-principal` is not consulted on this path |
| Enablement | OFF unless both `FLUX_MCP_ENABLED=true` and `FLUX_MCP_TOKEN` are set (`api/config.py`); otherwise every call answers 404 "MCP is not enabled" |
| Implementation | Hand-rolled (no MCP SDK): the surface is four methods over read-only tools, and this repository vendors every production dependency into App Service, so the SDK's dependency tail was not worth the audit |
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
| `FLUX_MCP_ENABLED=true` | App Service `FluxFinOps` application settings | Reapplied by nothing: it is standing configuration, not part of `.gitea/workflows/deploy.yml` |
| `FLUX_MCP_TOKEN` | Key Vault `kv-flux-prod`, referenced by the App Service | The token the endpoint compares against. Rotating it revokes every consumer at once; mirror the new value to the HATS platform vault (next section) in the same change |
| `FLUX_TRUST_EASYAUTH_HEADERS` | defaults to on under App Service | Unrelated to `/mcp`, which never reads the principal header; listed so nobody adds that dependency |

Verified live by HATS on 2026-08-30: token-only auth on `/mcp`, `tools/list` returning the semantic four with
12 models, no Entra needed.

## The HATS lane: `dev-aiops-mcp-flux-westus3-ca`

HATS does not point its agents at this endpoint directly any more. Since 2026-10-07 it fronts it with a Crown-built
read-only MCP server in the shape of its other product lanes, `mcp/flux-readonly` in `owner/hats-mvp`,
deployed as the Container App `dev-aiops-mcp-flux-westus3-ca` (internal ingress, Entra caller gate, its own managed
identity). The Flux bearer token (HATS Key Vault `flux-mcp-token`, a mirror of `FLUX_MCP_TOKEN`) is a Key Vault
reference on that one app; the agent runtime holds no Flux credential. Until that app is deployed and the runtime
flag `FLUX_LANE_VIA_CROWN_MCP` is on, the runtime keeps calling `/mcp` directly with the token, the shape since
2026-08-30.

What that server does with this endpoint:

- Forwards **exactly seven** tools, each as one `tools/call` here: `semantic_catalog`, `source_freshness`,
  `semantic_query`, `semantic_sql`, `get_cost_summary`, `get_governance_posture`, `search_opportunities`. Its one
  request primitive refuses any other name, so the other governed tools and the write tool have no code path from
  the agents. Widening is a reviewed commit on the HATS side, never discovery.
- Mirrors `SemanticQueryRequest`'s bounds and refuses with this repository's wording before a request leaves the
  HATS environment; row-caps results (JSON kept valid, `truncated: true`); passes through refusal text only when
  it is a governed refusal from here, and reports transport failures as fixed categories.
- Caps concurrent executions against `/mcp` at two across every HATS caller (runtime, ops app, Studio). This is
  the fleet-wide form of the per-process cap HATS added after the 2026-09-29 incident, when concurrent
  `search_opportunities` reads near the DuckDB memory limit spilled to disk and `/mcp` answered 500 for ten hours
  (fixed on this side by the `temp_directory` change).

The HATS records for the lane: `docs/mcp-catalog.md`, `docs/workload-identity-register.md`,
`docs/decisions.md` (2026-10-07) and checklist items FLUX-MCP-01..05 in `docs/reviews/autonomous-checklist.md`
of `hats-mvp`.

### Rotating the token

1. Set the new value as `FLUX_MCP_TOKEN` in `kv-flux-prod` and restart the App Service.
2. Set the same value as `flux-mcp-token` in the HATS platform vault (`dev-aiops-westus3-kv`). The HATS MCP app
   reads it as a versionless Key Vault reference and picks it up on its next restart or revision; while the direct
   path is still in use, the HATS runtime and ops apps need the same.
3. Confirm with HATS's smoke harness or one `tools/list` through the lane. A mismatch shows as HTTP 401 on the
   HATS side ("Flux refused the MCP token").

## Later: moving the reads out of Flux

The owner intends to move the analytical reads out of the Flux process eventually. The seam is already in place:
the HATS server keeps its tool names and payload shapes (`columns`/`rows`/`sql`/`rowCount` for the semantic
engine, the governed tools' JSON as Ask Flux returns it), and its request primitive is the one function to
replace. In that "native" mode the server would read Flux's published analytics snapshot (the immutable DuckDB
file `SnapshotPublisher` writes to private Blob storage, adopted today by the web process through
`AnalyticsSnapshotManager`) with the same semantic registry (`api/semantic_layer.py SEMANTIC_MODELS`). Nothing on
the HATS runtime side changes. What that move needs from this repository, when it is taken up:

- the semantic registry and `validate_expert_sql` as an importable package (or a vendored copy with a checksum),
  so the two servers cannot drift silently;
- read access to the snapshot container for the HATS MCP app's identity (a storage data-plane role on that
  container only), and a published `dataThrough` to serve `source_freshness` without the Flux process;
- the governed FinOps tools (`get_cost_summary`, `get_governance_posture`, `search_opportunities`) either stay
  proxied to `/mcp` or are reimplemented over the snapshot; they read operational-plane state too
  (acknowledgements, boards), which the snapshot does not carry.

Until then `/mcp` stays the contract, and this page is where a change to it is recorded first.
