# Explore — SQL Console + Command Center

The `#/analytics` surface. Two tabs, both live against the governed semantic
layer — no sample data, no client-side SQL emulation.

## SQL Console · Ask Flux (default tab) — `SqlConsolePage.tsx`

- **Run** POSTs the editor's SQL to `POST /api/semantic/sql`. The backend
  validates it with `api/expert_explorer.validate_expert_sql` (single
  read-only SELECT, `semantic_*` views only, no file/system functions, DDL
  and writes rejected) and executes with a 2 000-row cap and a watchdog.
  Validator refusals come back as the inline warning — they name the
  governed views, so a wrong table name teaches the right one.
- **Ask Flux** POSTs a natural-language question to `POST /api/semantic/expert`.
  The model proposes SQL, the same validator gates it, the result comes back
  with an explanation, assumptions, and chart hints — and the generated SQL
  lands in the editor so the user can tweak and re-run it. When no AI
  provider is configured the panel says so (503) and the console keeps
  working manually.
- Results render as an auto-picked chart (DuckDB column types drive the
  encoding: time × measure → area/line, time × dimension × measure → stacked
  bands folded to 8 series + Other, dimension × measure → bars, single row →
  KPI tiles) above a paginated table. `QuickChart.tsx` switches to a bar or
  line chart of two chosen columns (summed per X, top 30 bars).
- Ask Flux answers are reviewed (`api/semantic_console.review_expert_sql`):
  a Flux virtual tag read as a `resource_type` filter, spend taken from the
  inventory estimate, or a virtual tag view summed across dimensions earns
  one correction round, and anything still wrong comes back as `warnings`
  shown above the result. Console SQL gets the question-free checks.
- When the 2 000-row cap is hit, a notice says the chart and table are
  partial. **CSV / XLSX** re-run the SQL through `POST /api/semantic/sql/export`
  (same validator, 50 000-row cap, `_tabular_export` formula escaping and an
  XLSX Metadata sheet with the SQL and snapshot version).
- **Examples** come from `GET /api/semantic/examples`: the same examples the
  NL-to-SQL prompt quotes as worked examples and the test suite executes,
  including virtual tag spend.
- The **Governed views** rail (`SchemaBrowser.tsx`) reads `GET /api/semantic`
  with availability dots, then per view `GET /api/semantic/columns` (served
  columns, types, descriptions) and `GET /api/semantic/columns/values` (top
  values or range) on demand, plus starter queries.
- History (25 runs) and saved queries (20) persist per browser in
  localStorage.

## Flux virtual tags

`semantic_virtual_tag_assignments` (resource × dimension → value and how it
was assigned) and `semantic_virtual_tag_spend` (daily cost facts × dimension,
actual and amortized in separate columns, Unclassified kept so values
reconcile to total spend) read tables that
`api/semantic_virtual_tags.py` evaluates with the virtual tag report's own
logic at `refresh_current_views` and at every snapshot publication. Both
views repeat rows once per dimension: filter or group by `dimension_key`.

## Command Center — `CanvasPage.tsx`

Executive canvas over the last 30/60/90 days (switcher in the header): KPI
strip with gradient sparklines (billed, effective, coverage, ESR), billed vs
effective hero with an average reference line, top services, 7d movers,
anomaly bars, estate donut. Every tile is a `POST /api/semantic/query`; a
failed tile renders its real error state (503 reads as "data is catching
up") and never substitutes invented numbers.

## Contracts

- `semanticTypes.ts` mirrors `api/semantic_layer.py` SEMANTIC_MODELS so
  model/measure/dimension literals are compile-checked.
- `chartTheme.ts` binds all chart chrome to the `--chart-*` theme tokens.
- Types: `SemanticQueryResult` (semantic queries), `SemanticSqlResult`
  (console SQL), `ExpertExplorerResult` (Ask Flux) in `src/types.ts`.

The 63-card catalog that used to live here (registry.ts) is gone: every card
was another query against the analytical plane, and one working console plus
one curated canvas answer the same questions. `?explore=legacy` still routes
to the old builder page for one release.
