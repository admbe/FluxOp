# Knowledge service

Typed, evidenced relationships over the estate, served from PostgreSQL and
computed from the same domain code the reports use. Design and rationale:
`assessment/knowledge-graph-spec.md` and `assessment/implementation-plan.md`
in the parent workspace. This page is the operator's view.

## What it is

A logical knowledge graph stored relationally. Each relationship is an
**assertion**: subject, predicate, object (or scalar value), the source
system and record it came from, the method version that produced it, a
confidence class, reasons, evidence references, and validity/recording
intervals. Identical observations refresh `last_observed_at`; a changed
claim closes the old version and opens a new one; a claim missing from a
*complete* adapter run is closed. Nothing is ever deleted.

Money is never computed here. Cost context calls `avd_cost.build_cost_detail`
for host pools and sums `costs_current` once per canonical id for VMs, keyed
by the ids the graph selects.

## Predicates (v1)

| Predicate | Subject → object | Source | Confidence |
|---|---|---|---|
| `CONTAINS` | scope → resource / scope | parsed ARM id | exact |
| `ATTACHED_TO` | disk / NIC → VM | `resources_current` `managedBy`, `properties.virtualMachine.id` | exact |
| `REGISTERS` | SQL VM registration → VM | `resources_current` `properties.virtualMachineResourceId` | exact |
| `MEMBER_OF` | VM → host pool (single-valued: one pool per VM, confirmed 2026-09-21) | `avd_inventory` session host register | exact; a VM the register lists under two pools gets no membership and a warning |
| `USES` | host pool → storage account | `avd_profile_shares` via `avd_profile.attribute_account` | rule (tag) or heuristic (resource group, name) |
| `CLASSIFIED_AS` | VM → `workload=SQL` | `sql_workloads.classify_vm` | exact (registration) or rule (image/name/tag) |

Not covered yet: hosts known only from heartbeats or name stems (which the
AVD cost service still prices), diagnostics destinations, runtime
dependencies, ownership. The API says so in every `coverage` block.

## Switching it on

| Setting | Default | Meaning |
|---|---|---|
| `FLUX_KNOWLEDGE_ENABLED` | `false` | Mounts `/api/knowledge/*`, runs the job, shows the UI entry points |
| `FLUX_KNOWLEDGE_DATABASE_URL` | operational URL | PostgreSQL to use; schema `knowledge` is created on first use |
| `FLUX_KNOWLEDGE_POOL_SIZE` | `4` | Separate bounded pool; never borrows from the operational pool of 8 |
| `FLUX_KNOWLEDGE_DUCKDB_PATH` | `data/flux-knowledge.duckdb` | Dev fallback when no URL is set |

Materialize with the WebJob `flux-knowledge-materialize` (every six hours)
or by hand:

```bash
python -m api.jobs knowledge-materialize
```

The job reads the analytical snapshot the web serves plus the operational
store, writes only the `knowledge` schema, takes a singleton lease, and
never takes the DuckDB writer lease. One adapter failing closes nothing.

## History, rollback and reviews (Workstream 2)

- **Two times per claim.** `validFrom/validTo` say when the claim held in the
  world; `recordedFrom/recordedTo` say when Flux knew it. Reads take
  `knownAt` (replay what Flux had recorded then) and `asOf` (claims valid
  then). A late correction keeps the earlier recorded version.
- **Generations are never rewritten.** `POST /api/knowledge/rollback`
  (admin) makes an earlier generation active; every read is then pinned to
  the instant just before the next generation was built and says so in
  `pinnedKnownAt`. The next materialization moves forward again.
- **Closure is scoped.** An adapter reports the subscriptions it covered.
  Claims missing from a run are closed only inside those subscriptions, so
  one scope's collector failure keeps that scope's edges. An adapter also
  declares its source systems, so a complete run that sees nothing can
  still close what those systems asserted before.
- **Reviews.** `POST /api/knowledge/reviews` (admin) records a confirmed or
  rejected decision on a classification with a rationale, actor and the
  assertion version reviewed (a stale version is a 409). A confirmation
  writes a dated `manual` override through the existing virtual-tag service,
  so the effective winner changes by the established path; the outcome is
  recorded on the review. Rejections are recorded only. Graph inferences
  never enter the effective-tag winner on their own.
- **Outbox.** Generation switches, rollbacks, reviews and virtual-tag
  override writes land in `kg_outbox` as durable, deduplicated events.
  Tag writes cross a store boundary, so they are recorded after commit and
  never block the write.
- **Reconciliation.** `python -m api.jobs knowledge-reconcile` (WebJob
  `flux-knowledge-reconcile`, daily) compares source counts with the
  projection, finds edges pointing at unknown entities, duplicate aliases,
  stale claims and pending events, and records the report; `status()` shows
  the latest. It exits 1 on problems and changes nothing.
- **PostgreSQL hardening.** A unique index guarantees one active version
  per assertion; row-level policies bound to `flux.tenant_id` are applied
  where the role allows; a `btree_gist` exclusion constraint forbids
  overlapping recorded ranges where the extension can be created.
  `status().hardening` reports which of these took effect on the server.
- **Scoped cache.** Read results are cached for 30 s keyed by tenant,
  permission scope, generation and temporal context, never by arguments alone.

Load (local PostgreSQL 16, default config, `scripts/knowledge_loadtest.py`):

| Scale | Apply | Entity lookup p95 | One-hop p95 | Hub one-hop p95 |
|---|---|---|---|---|
| 10k entities / 20k assertions | 23 s | 1.3 ms | 18 ms (833-degree hub: 16 ms) | |
| 100k entities / 204k assertions | 307 s | 1.5 ms | 4 ms | 25 ms at in-degree 8,333 |

Neighbour reads are one indexed SELECT per direction, unioned; an OR across
`subject_id` and `object_id` scanned the table (184 ms p95 at 100k before
the rewrite). Writes are row-by-row; batching is the first optimization if
apply time matters at 100k+.

## Investigation workspace, graph views and the assistant (Workstream 3)

- **ContextEnvelope.** `frontend/src/context.tsx` keeps the investigation
  context in the URL hash (`sel`, `basis`, `from`, `to`, `scope`, `gen`,
  `inv`) so a link reproduces the view. Authorized scope is never in the
  URL; the server resolves it. Ask Flux receives the envelope as its
  existing `selectedResourceId` and `filters` context and shows grounding
  chips the user can remove.
- **GraphViewSpec.** `POST /api/knowledge/view` takes roots, a purpose
  (`neighborhood`, `dependencies`, `ownership`, `cost`, each a predicate and
  direction preset), optional predicates/direction, depth (1–4), limits (at
  most 100 nodes / 300 edges), entity-type filters and `knownAt`/`asOf`.
  The server does the bounded breadth-first expansion (5,000 visited, 2 s),
  authorizes every intermediate node, folds overflow into per-type groups
  with counts, and returns the effective spec, a view hash, `truncated`,
  `truncatedBy` and `complete`. It never calls a cut view complete.
- **Renderer.** `components/GraphCanvas.tsx` draws only what it is handed.
  Spike on 100 nodes / 300 edges: the deterministic grouped layout (root
  centre, one ring per depth, sorted by type and name) took 0.4 ms at p95
  and is independent of input order; d3-force took 68 ms for 300 ticks and
  is reproducible. Grouped is the default; force is an option. No layout
  animates. Nodes are focusable buttons (arrows move, Enter selects, O
  opens, Escape clears); a text list of the same nodes sits under the
  canvas. Colour is entity type with a legend; inferred edges are dashed;
  classified nodes carry a badge; groups are square, never circles.
- **Workspace.** `#/knowledge?id=…&view=table|graph&purpose=…&depth=…`:
  Table and Graph over the same authorized result, a purpose selector,
  kind filters, a context side slot (Detail | Evidence) and Save view.
  Selecting a node highlights the table row, fills the slot and grounds
  the assistant (`sel` in the hash). Evidence opens in the slot on this
  page and as a drawer elsewhere (`components/EvidenceInspector.tsx`, also
  used by the inventory panel's "Why?" on a virtual tag).
- **Saved views.** `GET/POST /api/knowledge/views`, `GET/DELETE
  /api/knowledge/views/{id}`: the effective spec, a name and notes; private
  unless shared; owner-only updates with an optimistic version.
- **Assistant tools** (offered only when the feature is on): `get_entity`,
  `get_entity_neighbors`, `explain_relationship`, `get_entity_cost`,
  `build_graph_view`. They call the same service with the caller's session
  scope, bypass the executor's name+arguments cache, and return errors as
  data. `build_graph_view` returns a `uiIntent` (`preview_view`) carrying
  the validated spec; the app, not the model, decides what to open.

## FinOps intelligence (Workstream 4)

- **Recommendations and decisions are entities.** The `recommendations`
  adapter projects every governed opportunity (`opportunity:<id>`, identity
  from the existing opportunity id) and every right-sizing board assignment
  (`rightsizing:<vm>`) as Recommendation entities with `TARGETS` edges to
  their resources. Acknowledgements (planned, accepted risk, snoozed) and
  board decisions become Decision entities with `DECIDES` edges, reviewed
  confidence, actor, time and note. ServiceNow remediation state is a
  property on the recommendation, an execution axis that never implies a
  decision, and a decision never implies execution.
- **Sequencing.** `POST /api/knowledge/prerequisites` (admin) declares
  that one recommendation must wait for another; a cycle in the active
  `REQUIRES` graph is refused. Declared claims go through the same
  versioned apply as observed ones, as a partial run.
- **Unattributed AVD spend.** `GET /api/knowledge/avd/unattributed?days=`
  takes the estate service's shared bucket (the calculator) and adds, per
  resource, why the graph could not attribute it (unattached disk, VM not
  in the register, storage account without collected profile shares or an
  avd-pool tag, shared network/monitoring/backup with no allocation policy,
  billed but gone from inventory) and what would attribute it. UI:
  `#/knowledge?report=avd-unattributed`.
- **Assistant.** Two more tools, `get_recommendation_context` and
  `get_avd_unattributed_spend`, and answer actions built on the server from
  validated tool results (open the workspace at the view the assistant
  retrieved, open an entity's relationships, open the unattributed report).
  The model never emits a route.

Real estate (snapshot 506): 8,310 opportunities become recommendations in
one run; the 30-day unattributed AVD figure is $7,819 across 102 resources,
of which eight storage accounts with no collected profile shares account for
$6,820. Acknowledgement decisions live in the operational PostgreSQL, so a
local run against a snapshot copy shows none.

## API

All `GET`, reader-gated, scope-filtered on the server.

| Route | Returns |
|---|---|
| `/api/knowledge/status` | active generation, counts, predicate dictionary |
| `/api/knowledge/entities?search=` | entities by name or id within scope |
| `/api/knowledge/entity?id=` | entity by knowledge id or ARM id, with classifications |
| `/api/knowledge/neighbors?id=&predicates=&direction=&limit=&offset=` | one-hop edges with provenance; `total`, `truncated`, `hiddenByScope`, `coverage` |
| `/api/knowledge/assertion?id=` | why: versions, method, reasons, evidence records |
| `/api/knowledge/cost?id=&days=` | governed cost plus inclusion paths |
| `/api/knowledge/reviews?id=` | review history for an entity |
| `POST /api/knowledge/reviews` | admin: confirm or reject a classification (version-checked) |
| `POST /api/knowledge/rollback` | admin: make an earlier generation active |
| `POST /api/knowledge/view` | bounded graph view from a GraphViewSpec |
| `/api/knowledge/recommendation?id=` | a recommendation's targets, decisions, prerequisites and execution; or a resource's recommendations |
| `POST /api/knowledge/prerequisites` | admin: declare a prerequisite (cycles refused) |
| `/api/knowledge/avd/unattributed?days=` | unattributed AVD spend with reasons and remedies |
| `GET/POST /api/knowledge/views`, `GET/DELETE /api/knowledge/views/{id}` | saved views |

`knownAt` and `asOf` (ISO-8601) are accepted by entity, neighbors and assertion.

Out-of-scope entities answer 404, never 403: existence is not disclosed.

## UI

`#/knowledge?id=<arm id or entity id>`; reached from the inventory resource
panel ("Relationships and evidence") when the feature is on. Table first:
entity facts, classifications with "Why?", the relationship table with a
confidence pill and dashed marker for inferred rows, an evidence drawer, and
cost context for VMs and host pools.

## Tests

```bash
python -m unittest tests.test_knowledge_identity tests.test_knowledge_adapters \
  tests.test_knowledge_store tests.test_knowledge_service tests.test_knowledge_materialize \
  tests.test_knowledge_foundation tests.test_knowledge_graph tests.test_knowledge_finops
```

The store and materialize tests run on DuckDB always and on PostgreSQL when
`FLUX_TEST_POSTGRES_URL` is set; `docker-compose.test.yml` provides one.
The PostgreSQL run is the one that proves transaction and constraint
behaviour. Browser tests: `frontend/e2e/knowledge.spec.ts`.
