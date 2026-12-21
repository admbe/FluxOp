# Flux virtual tags

Last reviewed: 2026-09-12
Implementation: `api/virtual_tags.py` (validation and evaluation), `api/virtual_tags_store.py` (rules, dimensions, overrides, showback), `api/virtual_tags_config.py` + `api/virtual_tags_config_store.py` + `api/virtual_tags_config_routes.py` (editor writes, export/import, change sets), `api/operational_store.py` (storage), `frontend/src/components/virtualTags/` (editor)

## Purpose

Virtual tags are governed business metadata stored in Flux. They make cost and inventory classifiable even when Azure native tags are absent, inconsistent, inherited from another source, or not yet approved for write-back. They are not automatically written to Azure.

Flux now treats virtual tags as first-class reporting dimensions. Administrators manage dimensions, rules, per-resource overrides and configuration export/import under **Administration → Configuration → Virtual tags**; the page is shown only to Flux.Admin and every endpoint behind it enforces the admin role. Readers use virtual tags under **Reports → Governance & allocation → Virtual tag showback**.

## Two-plane placement

| Object | Plane | Why |
|---|---|---|
| `virtual_tag_dimensions` | Operational (PostgreSQL / operational DuckDB) | Admin-managed metadata; must survive analytical snapshot restores |
| `virtual_tag_rules` + `virtual_tag_rule_audit` | Operational | Versioned, audited business policy — not derived evidence |
| `virtual_tag_overrides` (manual + imported) | Operational | Resource-specific assignments with optimistic-concurrency rollback |
| `virtual_tag_change_sets` | Operational | Who applied an import, reorder, override edit or rollback, when, and the before/after state a rollback restores |
| Effective virtual tag evaluation | Derived at read time from operational rules + analytical `resources_current` | Re-evaluation happens on every report/inventory query, not at snapshot time |
| Virtual-tag cost allocation | Analytical (`daily_cost_history` + `resources_current` join at query time) | Uses current-state reclassification — see limitations below |

Operational state is therefore durable across analytical snapshot publication/restore, while the cost allocation view is always computed from the freshest inventory + cost evidence.

```mermaid
flowchart LR
    Op[("Operational plane\nvirtual_tag_dimensions\nvirtual_tag_rules / overrides")]
    Anal[("Analytical plane\nresources_current\ndaily_cost_history")]
    Op --> Eval{"Effective tag\nprecedence engine"}
    Anal --> Eval
    Eval --> Report["Virtual-tag showback\n& Ask Flux get_virtual_tag_showback"]
    Eval --> Inventory["Inventory\nvirtualTagKey/Value filter"]
```

## Data model

- **Dimension**: a reusable business axis such as `BusinessRegion`, `CostCenter`, `Application`, `Owner`, or `Environment`.
- **Rule**: an effective-dated, prioritized include or exclude assignment for a dimension.
- **Override**: a resource-specific manual or imported assignment.
- **Native tag**: the tag inventoried from Azure. It remains the lowest-precedence fallback.

Effective-value precedence is:

1. Manual override
2. Imported override
3. Matching virtual-tag rule, lowest numeric priority first
4. Azure native tag

An exclusion rule can suppress a rule-derived assignment. It never deletes or conceals a manual, imported, or native value.

A dimension's **default value** is an ordinary rule, not a separate mechanism: priority 1000 with the single condition "native tag `<dimension key>` does not exist". It therefore applies only when no override or other assignment rule supplies a value and the resource has no native tag with that key. The editor creates, updates and deactivates that rule from the dimension form and marks it `default` in the rule list.

### Override resource IDs are case-insensitive

Azure resource IDs are case-insensitive, so override lookups compare `lower(resource_id)`. Before 2026-09-12 they compared the stored value exactly, so the showback report, inventory and effective-tag lookups never matched an override row stored mixed-case, which rows written outside the API (the DC2A direct import) can be. Every override write (the override import and rollback endpoints, configuration import, and the override editor) now stores the lower-cased ID and replaces any differently-cased copy of the same resource and key. Existing mixed-case rows are not migrated: they match as they are, and the next write to that override normalizes it. Where differently-cased copies of one override exist, evaluation applies the manual copy over the imported one, then the most recently updated. PostgreSQL has an expression index, `virtual_tag_overrides_lower_resource_idx`, so per-resource lookups stay indexed.

## Rule criteria

Rules support nested condition groups. A group can require all members (`AND`) or any member (`OR`). Groups can contain conditions and child groups. Comparisons are case-insensitive.

Supported fields:

- Subscription ID and subscription name
- Resource group
- Resource type
- Azure region
- Resource name
- Native tag key/value
- Service name
- Meter category, when the evaluated source exposes it
- Billing scope, when the evaluated source exposes it

Supported operators:

- `equals`
- `not_equals`
- `contains`
- `starts_with`
- `in`
- `exists`
- `not_exists`
- `matches`: a case-insensitive glob (`*`, `?`, `[seq]`) on any field, the generalized form of the legacy `namePatterns`. Added 2026-09-12; before that an unknown operator failed closed and could not be saved, so no existing rule changed meaning.

Every operator except `exists` and `not_exists` accepts `value` or a `values` list; for `contains`, `starts_with`, `matches` and `in` any listed value can match.

Unknown fields and operators fail closed. Empty groups do not match. Legacy rules using `subscriptionIds`, `resourceGroups`, `resourceTypes`, `regions`, `nameContains`, `namePatterns`, `tagEquals`, and `tagExists` continue to evaluate unchanged.

## Preview and lifecycle

Preview is read-only and returns the affected-resource count, total inventory count, a resource sample, and current monthly ActualCost for matching resources. Saving creates a version; later edits, activation, and deactivation increment the version and append rule audit records (`virtual_tag_rule_audit`). Delete in the UI is a reversible soft delete (`inactive`).

Rules may have `effectiveFrom` and `effectiveTo` dates. Inactive or out-of-window rules do not participate in evaluation.

## Administration editor

**Dimensions & rules.**
- **Dimensions:** create, edit, disable and re-enable them. Move them up or down to set the order reports list them in (`position`; 0 means unordered, sorted by name after ordered ones). Set or clear a default value. A dimension that rules or overrides reference but that is not registered appears as *discovered* and can be registered.
- **Rule list:** each dimension's rules appear in evaluation order: lowest priority first, and among equal priorities the rule the engine lets win (highest `ruleId`) first. Equal priorities are flagged as ties.
- **Reordering rules:** moving a rule rewrites that dimension's priorities to strictly increasing values, reusing the existing numbers where possible. Each moved rule gets a new audited version, and the whole reorder is one change set.
- **Rule actions:** create, edit, duplicate, enable and disable (disabling is the reversible soft delete).
- **Conditions:** the condition editor builds nested AND/OR groups over every field and operator above. New groups can be added up to three levels deep; deeper groups created through the API still display and edit.
- **Legacy-format rules:** they are shown read-only. An explicit **Convert** turns them into the same conditions in the new format, and a preview confirms the matched count before saving.
- **Inline validation:** it mirrors the backend (name, dimension key, value, priority range, dates, empty groups, missing values and tag keys), and the backend still validates every save.

**Preview.** The rule preview shows the conditions' matched count, matched monthly ActualCost and a sample. It also runs an import dry run of the draft rule, reporting how many resources would actually change effective value after overrides, other rules and exclusions, with before/after samples.

**Overrides.** Search overrides by resource ID, value or note, filter by dimension and source, and page through them. You can add, edit and delete overrides. Each write is a change set, and the notice offers **Undo**, which rolls that change set back.

**Import & export.** Export, import with a dry run, and a history of change sets with rollback. The next section covers these.

## Export and import

### Formats

- **JSON** (`GET /api/virtual-tags/config/export`): the lossless configuration document. Exporting, then importing into an empty environment, then exporting again gives the same dimensions, rules (with their IDs, priorities and conditions) and overrides. `version`, `updatedBy`, `updatedAt`, `exportedAt` and `exportedBy` are informational and ignored on import.

  ```json
  {
    "format": "flux.virtual-tags.config",
    "schemaVersion": 1,
    "exportedAt": "2026-09-12T14:00:00+00:00",
    "exportedBy": "Example Admin",
    "dimensions": [
      {"key": "BusinessRegion", "name": "Business region", "description": "", "status": "active", "position": 1}
    ],
    "rules": [
      {"ruleId": "6f0c…", "name": "EU by region", "tagKey": "BusinessRegion", "tagValue": "EU", "effect": "include",
       "priority": 50, "status": "active", "effectiveFrom": null, "effectiveTo": null,
       "conditions": {"combinator": "and", "conditions": [{"field": "region", "operator": "in", "values": ["westeurope"]}], "groups": []}}
    ],
    "overrides": [
      {"resourceId": "/subscriptions/…/virtualmachines/vm-01", "tagKey": "BusinessRegion", "tagValue": "EMEA", "source": "manual", "note": ""}
    ]
  }
  ```

  A file may contain any subset of the three sections. An unsupported `schemaVersion` or `format` is rejected; a missing `schemaVersion` is read as version 1 with a warning.
- **XLSX** (`?format=xlsx`): an About sheet plus `Dimensions`, `Rules` and `Overrides` sheets with the same fields. Strings are written as strings, so a value starting with `=` never becomes a formula.
- **CSV** (`?format=csv&section=dimensions|rules|overrides`): one section per file, UTF-8 with a byte-order mark. A value starting with `=`, `+`, `-`, `@`, tab or carriage return is written with a leading apostrophe against spreadsheet formula injection, and import strips exactly that apostrophe.

Tabular rule rows carry `conditions` as JSON text, so nested groups survive a spreadsheet round trip; `conditionsSummary` is readable text that import ignores. Imports need every exported editable column (start from an export). A blank `ruleId` matches an existing rule with the same dimension and name, or creates a new rule; a blank `position` keeps a dimension's current order. Override resource IDs are compared and stored lower-cased (see above), so casing never counts as a change.

### Modes

- **Merge** adds and updates what the file contains and removes nothing.
- **Replace** also removes what a section in the file leaves out. Rules and dimensions become `inactive`, the same reversible soft delete the editor uses, and overrides are deleted. Sections that are not in the file are never touched, so an overrides-only CSV cannot affect rules.

### Validation and dry run

`POST /api/virtual-tags/config/import/dry-run?format=&mode=&fileName=` takes the file as the raw request body (25 MB; at most 100,000 items per section).

**Validation.** It locates every problem by section, row or item, and field. Rules go through the same `validate_rule` the editor's save uses, plus date format checks. Duplicate dimension keys, rule IDs and overrides are errors, as are ambiguous name matches, bad keys, sources or JSON. Warnings cover empty condition values and assignments to unregistered or inactive dimensions.

**Dry run.** It only reads. It returns:
- the added, changed and removed counts per section, with a field-level diff (before and after);
- for each rule, how many inventory resources its conditions match before and after;
- the matched-resource impact: how many current inventory resources change effective value per dimension (gain a value, lose it, or change it), their monthly ActualCost, a before/after sample, and overrides for resources not in current inventory. Impact is resolved with the same `effective_tags` the reports use, so precedence, exclusions and effective dates count.

### Apply, audit and rollback

`POST /api/virtual-tags/config/import/apply` takes the same file and query plus the dry run's `baseFingerprint` and `planFingerprint`:
- **Stale check:** if the configuration changed since the dry run, or the file or mode differs, apply returns 409 and nothing changes.
- **Atomic write:** state check, plan and every write run in one transaction, so the import applies completely or not at all. PostgreSQL also takes an advisory lock; the DuckDB development store uses an explicit transaction.
- **Rule audit:** rule writes add versions and `virtual_tag_rule_audit` rows (with the change set ID) exactly as editor saves do.
- **Change set:** the import is recorded in `virtual_tag_change_sets` with the actor, time, source file, format, mode, summary and every item's before/after state.
- **No-op:** an import that changes nothing records nothing.

`GET /api/virtual-tags/config/change-sets` lists the history. `POST /api/virtual-tags/config/change-sets/{id}/rollback` restores it:
- **Concurrency guard:** it uses the same optimistic-concurrency contract as the override rollback endpoint. An item is restored only while it still holds the value the change set wrote, so later edits are never overwritten.
- **Dry run first:** `?dryRun=true` reports what is restorable and what conflicts.
- **Conflicts:** by default any conflict rolls back nothing (409); `?allowPartial=true` restores the rest.
- **Restore detail:** rules and dimensions created by the change set are removed (their audit history remains), and deleted overrides are recreated with their note.
- **Record:** the rollback is itself a change set that references the original, which is marked `rolled_back`.

The editor's reorders and override edits use the same change sets, so they are audited and can be undone the same way. The existing `POST /api/virtual-tags/overrides/import` and `/overrides/rollback` endpoints and the production deployment script are unchanged apart from the case-insensitive resource IDs.

## Reporting behavior

The Virtual tag showback provides:

- Dimension and value filters
- Historical/current cost totals by value
- Classified and Unclassified cost
- Monthly trend lines
- Resource-level cost and assignment provenance
- Links from resources to Inventory
- CSV export

Ask Flux exposes the same governed data through `get_virtual_tag_showback`, so questions such as "show amortized cost by BusinessRegion" use the report contract rather than invented SQL. Inventory questions can also pass `virtualTagKey` and `virtualTagValue` to the governed inventory tool (`search_inventory`).

Cost allocation uses effective virtual tags, so an allocation key configured under Administration can refer to a virtual dimension. This is what permits migration from subscription-as-region to a governed `BusinessRegion` dimension without first writing native Azure tags.

Historical charge rows are evaluated through current inventory and the current rule set. Flux intentionally labels charge rows with no resolvable resource as `Unclassified`. This is current-state reclassification, not slowly-changing historical tag reconstruction. The report exposes that limitation in its lineage note.

## API

Reader endpoints:

- `GET /api/virtual-tags/dimensions`
- `GET /api/virtual-tags/effective?resourceId=...`
- `GET /api/reports/virtual-tags`
- `GET /api/reports/virtual-tags/export`

Administrator endpoints:

- `POST /api/virtual-tags/dimensions`
- `DELETE /api/virtual-tags/dimensions/{key}`
- `GET|POST /api/virtual-tags/rules`
- `POST /api/virtual-tags/rules/{id}/status`
- `DELETE /api/virtual-tags/rules/{id}`
- `POST /api/virtual-tags/preview`
- `POST /api/virtual-tags/overrides/import`
- `POST /api/virtual-tags/overrides/rollback`
- `POST /api/virtual-tags/dimensions/reorder` (`{"keys": [...]}`, every registered dimension)
- `POST /api/virtual-tags/rules/reorder` (`{"tagKey": ..., "ruleIds": [...]}`, every rule of the dimension, highest precedence first)
- `GET|POST|DELETE /api/virtual-tags/overrides` (list with `search`, `tagKey`, `source`, `limit`, `offset`; save one; delete one by `resourceId` + `tagKey`)
- `GET /api/virtual-tags/config/export` (`format=json|xlsx|csv`, `section=dimensions|rules|overrides`)
- `POST /api/virtual-tags/config/import/dry-run` and `/config/import/apply`
- `GET /api/virtual-tags/config/change-sets`
- `POST /api/virtual-tags/config/change-sets/{id}/rollback` (`dryRun`, `allowPartial`)

Report query parameters are `dimension`, `value`, `costType`, `startDate`, and `endDate` (currency is selected per the governing report contract).

## Scoring and telemetry note

Virtual-tag assignment itself is not scored, but downstream right-sizing confidence and anomaly severity that use telemetry coverage are affected by whether the resources behind a virtual-tag value have recent `telemetry_metric_summaries`. A `BusinessRegion` slice with many uncovered resources will show lower confidence on its optimization candidates.

## Native Azure tags versus virtual tags

Virtual tags are not merely a count of resources awaiting Azure write-back. One resource can have several virtual dimensions, imported worksheets can produce many resource/key assignments, and rules can classify inventory dynamically without persisting one row per match. Consequently, virtual assignment counts can be much larger than a native-tag deployment candidate count.

Native write-back is a separate governed workflow. It requires an approved scope, a dry-run plan, exact pre-change capture, permission checks, and an optimistic rollback. Flux reporting does not depend on native write-back.

## Operational notes

- **Build:** `2.0.0` + `ca66a85` (`version.json` stamped by `.gitea/workflows/deploy.yml`).
- **Pipeline safety-net** reapplies `FLUX_HOST`/`FLUX_PORT`/`WEBSITE_SKIP_RUNNING_KUDUAGENT`/`FLUX_AUTH_MODE` on every deploy; `GET /config/appsettings` returning `{}` (2026-08-08) must not be used for read-modify-write.
- **Ports:** dev `8765` / Rill `8786` / prod `8000` (see `docs/architecture.md`).
- **Snapshot mode:** virtual-tag rules/overrides are operational (survive snapshot restores); cost allocation is derived at query time from analytical snapshots.

## Deployment and rollback

Application deployment follows the normal `main` Azure DevOps pipeline. Schema initialization is additive:

- Creates `virtual_tag_dimensions` if absent (operational plane).
- Adds `virtual_tag_rules.effect` with default `include` if absent.
- Adds `virtual_tag_dimensions.position` with default `0` if absent (existing dimensions keep their name order).
- Creates `virtual_tag_change_sets` if absent.
- On PostgreSQL, creates the `virtual_tag_overrides_lower_resource_idx` expression index if absent.
- Retains existing rules, audits, and overrides; mixed-case override resource IDs are not rewritten.


## Shipped configurations

Flux ships virtual-tag configurations as files under `config/virtual-tags/`, in the JSON export format above, applied through the same dry-run and apply path as an upload (merge mode, fixed `ruleId`s so a re-import updates rather than duplicates). They appear under **Import & export → Shipped configurations**.

- `sql-workload.json` (2026-09-16): the `workload = SQL` dimension with the `sql-edition` and `sql-licence` dimensions and the two rules the engine can express (SQL resource-type prefixes; VMs named `*sql*`). The seed endpoint `POST /api/admin/virtual-tags/seed/sql-workload` adds `imported` overrides for what rules cannot reach (VMs known to be SQL only through a SqlVirtualMachine registration or a MicrosoftSQLServer image, and their disks and NICs) and never overwrites a manual override. See [SQL-WORKLOADS.md](SQL-WORKLOADS.md).

## Known limitations and next evolution

- Historical classification in the showback report (`virtual_tag_report`) applies **rules** as of each month's end, by their `effectiveFrom`/`effectiveTo` dates: a rule that starts in August does not reclassify July, and one that ended still classifies its own months. Native tags and overrides have no history, so their current values apply to every month, and a rule switched to `inactive` no longer applies to any month. The semantic layer (`semantic_virtual_tag_spend`) still materializes one current assignment per resource; full point-in-time assignment snapshots would need effective-dated journals on the analytical plane.
- Meter category and billing scope only match when those fields are present in the evaluated record.
- For the showback report, CSV is the canonical complete export; native multi-sheet XLSX remains a reporting enhancement there. (The configuration export above already offers XLSX.)
- Import impact is computed against current inventory (`resources_current`) and current ActualCost. Resources that only appear in charge history are counted as overrides outside inventory, not evaluated.
- Service name, meter category and billing scope conditions only match where the evaluated source exposes those fields, so inventory-based previews and import impact show no matches for them.
- Replace mode deactivates rules and dimensions rather than deleting them, so an environment keeps inactive leftovers that the source export did not contain. They do not evaluate.
