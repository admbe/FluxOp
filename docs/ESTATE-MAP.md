# Estate map

An estate-wide, filterable map of the Azure estate in the knowledge service:
every VM, host pool, storage account, SQL registration and Log Analytics
workspace, joined by host-pool membership, profile-storage use and the network
traffic seen in VNet flow logs. It sits beside the bounded investigation
workspace (`#/knowledge`), which keeps its 100-node limit; the estate map is a
precomputed, read-only aggregate with its own limits.

This document is the contract between the three parts built in the
2026-09-25 sprint: the flow adapter, the estate-map API, and the page.
"As built" notes record where the implementation settled a point the
contract left open or deliberately differs from it.

## 1. Flow adapter (`api/knowledge/adapters/flows.py`)

**Source.** Traffic Analytics (`NTANetAnalytics`, `SubType == 'FlowLog'`,
`FlowStatus == 'Allowed'`) in the Log Analytics workspace named by
`FLUX_KNOWLEDGE_FLOW_WORKSPACE_ID` (customer id; prod: `shd-sentinel-westus3-log`,
`21e5996f-bcb6-4911-a2ee-f36a40c97845`). Empty setting: the adapter returns an
empty, *incomplete* result with a warning, so nothing is closed. The query
runs with the Flux managed identity (`api.jobs._credential(database.integration())`)
through `api.avd_job.LogAnalyticsClient`, over `FLUX_KNOWLEDGE_FLOW_DAYS`
(default 30) days, and is summarised in KQL; only the summary comes back.

Row formats observed in prod: `SrcVm`/`DestVm` = `"<resource group>/<vm name>"`,
subscription in `SrcSubscription`/`DestSubscription`, so the ARM id is
`/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Compute/virtualMachines/{vm}`.
`FlowType` values: `IntraVNet`, `InterVNet`, `UnknownPrivate`, `ExternalPublic`,
`AzurePublic`, `MaliciousFlow`. Flows = `AllowedInFlows + AllowedOutFlows`;
bytes = `BytesSrcToDest + BytesDestToSrc`. 30 days in prod: 15,078 VM pairs,
416 VMs, 27.2 M rows.

**Edges.**

| Predicate | Subject | Object | Meaning |
|---|---|---|---|
| `TALKS_TO` | vm | vm | traffic started by the subject reached the object |
| `TALKS_TO` | vm | external | traffic between a VM and a non-VM group, either direction |

`TALKS_TO` is added to `PREDICATES` (subject `vm`, object `vm` or `external`;
not single-valued). External groups are Flux-owned entities
(`custom_entity("external", "external:<group>", …)`) with groups:
`internet` (ExternalPublic), `azure-services` (AzurePublic),
`private-unknown` (UnknownPrivate: on-premises or unmapped private ranges),
`malicious` (MaliciousFlow).

**Stability rule.** Volatile numbers never enter the assertion content hash,
or every run would version ~15k assertions. The assertion carries only
subject, predicate, object, source_system `vnet_flows`, source_record
`"<src>|<dst>"`, method `ntanetanalytics@v1`, and one evidence id. The numbers
live in the evidence summary (evidence rows are upserted, so they refresh):

```json
{"flows": 181344472, "bytes": 399228316160, "ports": ["TCP/135", "TCP/445"],
 "firstSeen": "2026-08-26T…Z", "lastSeen": "2026-09-25T…Z", "days": 30,
 "direction": "out" | "in" | "both"}
```

Evidence locator: `workspace=<id>&src=<src>&dst=<dst>`. `ports` is the top 5
destination ports by flows. A pair seen in both directions is two edges.

**As built.** Both NICs of a VM-to-VM flow log it (the sender as outbound,
the receiver as inbound), so flows and bytes per pair are the *larger* of the
two sides, not their sum; summing doubled every VM-to-VM figure. Checked
against the CMDB traffic map: azwuklogmon100 to azwuksekdc102 is 178.8 GB over
30 days here, 371.8 GB (both sides summed) there. Live, 30 days: 14,993
VM-to-VM pairs, 1,190 VM-to-external rows, 442 VMs, 7.5 MB, 12 to 18 s.

**Completeness.** `complete=True` only when the query succeeded and was not
truncated; then pairs no longer seen are closed. Query failure or an unset
workspace: `complete=False`, `vnet_flows` not in `source_systems`, nothing
closed. Pairs below `FLUX_KNOWLEDGE_FLOW_MIN_FLOWS` (default 1) are dropped.

## 2. Estate-map API (`api/knowledge/estate_map.py`, route in `knowledge_routes.py`)

`GET /api/knowledge/estate-map` (reader). Built once per (tenant, active
generation, analytics publication) and cached in-process; scope-filtered per
request (`Scope.allows`), never cached per user.

Response:

```json
{
  "generationId": "…", "publicationId": "publication:554", "builtAt": "…Z",
  "window": {"flowDays": 30, "costDays": 30},
  "nodes": [ {
    "id": "<entity id>", "label": "vm-1", "kind": "vm|host_pool|storage_account|sql_vm_registration|log_workspace|external",
    "canonicalId": "/subscriptions/…", "subscriptionId": "…", "subscriptionName": "prod-sub",
    "resourceGroup": "rg", "region": "westus3", "env": "prod|dev|shared|…|''",
    "workload": "SQL|AVD|''", "hostPool": "<entity id>|null",
    "monthlyCost": 123.45, "attached": {"disks": 3, "nics": 1},
    "recommendations": {"open": 2, "monthlySavings": 40.5},
    "status": "live|dormant|suspect|''",
    "flags": ["noTraffic", "protectionStopped", "unattributed", "powerOff"],
    "traffic": {"flows": 123, "peers": 4}
  } ],
  "edges": [ {
    "id": "<assertion id>", "source": "<entity id>", "target": "<entity id>",
    "kind": "member_of|uses|talks_to",
    "flows": 123, "bytes": 456, "ports": ["TCP/443"], "lastSeen": "…Z"
  } ],
  "facets": {"subscriptions": [{"id", "name", "count"}], "resourceGroups": [...],
             "regions": [...], "envs": [...], "kinds": [...], "workloads": [...]},
  "totals": {"nodes": 0, "edges": 0, "hiddenByScope": 0},
  "truncated": {"nodes": false, "edges": false, "droppedEdges": 0, "minFlowsApplied": 0},
  "limits": {"maxNodes": 3000, "maxEdges": 15000},
  "warnings": ["…"]
}
```

Rules:

- Nodes: entities of the kinds above only. Disks and NICs fold into their VM
  (`attached`); recommendations are counts on their target, never nodes;
  scopes are facets, not nodes. A VM that only appears in flow logs (not in
  inventory) is still a node, `status: ''`, with a warning count.
- `monthlyCost`: amortized cost of the resource and, for a VM, its attached
  disks and NICs, over the latest 30 billed days scaled to a month, from the
  analytical database (`daily_cost_history`). `null` when unknown.
- `recommendations`: open opportunities whose `resourceId` matches, savings
  summed only over `savingsCounted` items (commitment alternatives excluded).
- `status`/`flags`: latest storage-audit verdict for storage accounts and
  vaults; `noTraffic` = a VM with no `TALKS_TO` in either direction when the
  flow source was complete; `protectionStopped` from the storage audit
  evidence; `unattributed` from the AVD unattributed explanation;
  `powerOff` when inventory says deallocated/stopped.
- `env`: tag `environment`/`env` (case-insensitive) on the resource, else
  inferred from subscription name prefix (`prod-`, `dev-`, `shd-`/`shared-`).
- `workload`: `CLASSIFIED_AS` value, or `AVD` for a host-pool member.
- Limits: at most 3,000 nodes and 15,000 edges; when over, drop `talks_to`
  edges with the fewest flows first and report `droppedEdges` and the
  effective `minFlowsApplied`; never drop membership edges.
- Performance: under 2 s from cache miss on prod snapshot 554 on the local
  rig; cached thereafter.

**As built.**

- Recommendation counts and savings come from the recommendation entities of
  the active generation (their `lifecycleStatus`, `savingsCounted`,
  `estimatedMonthlySavings`, copied from `database.opportunities` when the
  generation was built), not a fresh `opportunities` call, which took 13 s.
- The `unattributed` flag needs the AVD shared list (about 2.5 s); it is
  computed in the background, the first build waits at most 0.5 s, and a
  build without it says so in `warnings`.
- On real data (snapshot 554 plus live flow logs): 697 nodes (486 VMs),
  16,314 edges before limits, 15,000 returned (1,314 quietest links
  dropped, `minFlowsApplied` 4); cache-miss build 0.9 to 3.3 s, cache hit
  under 40 ms. The JSON is about 4.6 MB, so the route gzips it (about 1 MB)
  when the client accepts gzip; there is no app-wide compression because it
  would buffer Ask Flux's streamed answers.

## 3. Page (`frontend/src/pages/EstateMapPage.tsx`, route `#/estate-map`)

Cytoscape (`cytoscape` + `cytoscape-fcose`), in the style of the CMDB server
traffic map. Top bar: search; subscription, resource group, region,
environment, kind, workload filters; colour by (subscription, region, env,
workload, cost, recommendation, status); highlight (open recommendations,
dormant/suspect, no traffic, unattributed AVD, protection stopped, power off);
min-flows slider; toggles (external groups, AVD hosts, storage, isolated
nodes); group by (subscription, resource group, none); Fit, Re-arrange,
Table. Size by monthly cost; edge width by log(flows). Filters live in the URL
hash with the context envelope (`sel`, `basis`, …) preserved. Click a node:
side panel with cost, recommendations, flags, top peers and ports; "Open in
workspace" (`#/knowledge?id=<canonicalId>`) and "Ask Flux about this" (sets the
envelope selection). Click an edge: flows, bytes, ports, last seen, evidence.
The table view lists the filtered nodes with the same columns and CSV export.

**URL parameters** (Ask Flux builds links with these): `q`, `sub`, `rg`,
`region`, `env`, `kind`, `workload`, `hl`, `minFlows`, `color`, `group`,
`view` (map or table), `focus` (a node id: selected, centred, panel open).
Layer toggles are `ext`, `avd`, `storage`, `iso` (0 or 1), written only when
they differ from the default. An explicit filter beats a toggle
(`workload=AVD` shows AVD hosts), so a link never opens on an empty map.

**As built.** The default minimum flows shows roughly the busiest 800 links
(a percentile of all links left 8,751 of 15,000 on screen on real data);
the slider widens it. The map uses the full page width with no "On this
page" rail, refits when its container resizes until the user pans or
zooms, and lays out a backbone (membership plus each node's busiest link)
above a few hundred links so a full layout takes about 1 s.

## 4. Ask Flux

Knowledge tool `get_estate_map` (filters: subscription, resourceGroup, region,
env, kind, workload, highlight, entity, minFlows; `limit` ≤ 50) returning
counts, the top nodes by cost or flows, peers of an entity, and a server-built
action link to `#/estate-map?…` with the same filters.
