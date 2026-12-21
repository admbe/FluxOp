# Cost analysis

Open **FinOps → Cost analysis** (`#/cost-analysis`). This workspace uses the
subscription-level history already ingested by Flux; it does not query a CSP
billing root or require management-group Cost Management access.

## Working with a view

- Scope defaults to all connected subscriptions. Open Scope to search and select
  one or several subscriptions. No individual selections means all subscriptions.
- Quick views switch between accumulated costs, daily costs, service,
  subscription and resource views without clearing scope or filters.
- Change dates with the date fields, month arrows or This month. Choose actual
  (invoice) or amortized cost explicitly. One currency is displayed at a time;
  the initially selected currency is retained across subsequent filter changes.
- Group by service, subscription, resource group, location or resource. Area,
  column and table presentations are available. Grouped charts retain seven
  groups by absolute cost and include the entire remainder in Other, including
  negative adjustments. Resource tables list all attributed resources with search
  and progressive display; unassigned charges remain in the headline total.
- Select a service, location or resource-group value in the breakdowns to filter
  the whole workspace. Remove a filter using its chip or Clear filters.
- Save view stores the complete configuration in this browser. Share view copies
  a URL that reproduces the view for another authorized Flux reader. CSV exports
  recorded daily values (top seven plus Other when grouped); the resource table
  exports all attributed resource totals. Forecasts are not included in CSV.

## Interpretation

The forecast is Flux's governed weekday model, not Azure's model. The ungrouped
chart distinguishes recorded costs from estimated costs. Forecast points that
overlap recorded days are excluded. The period-end KPI appears only if the model
covers every remaining day in the selected period; otherwise it is Unavailable.
Dates can span up to 366 days. Historical periods may have no forward forecast.

Coverage and methodology disclose missing subscriptions, retained last-good
collections, day-level ingestion gaps, currency boundaries and billing latency.
Explicit date windows can include recent unfinalized billing data. Resource group
and location come from current inventory; deleted/unmapped resources appear in
Unallocated / Global/unmapped. Rings are omitted when a breakdown contains
negative values; the signed list remains available. No budget is inferred.

The existing `/api/reports/cost` reader endpoint accepts `subscriptionIds`
(repeated parameter), `resourceGroup`, `region`, and optional `groupBy` in addition
to its existing filters. A grouping returns bounded `groupedDaily` series in the
same snapshot read as the headline and breakdowns. All scope filters apply to
the current period, comparison period, cost-basis comparison and forecast.

Validation: `tests/test_cost_analysis.py`, `tests/test_reporting.py`, and
`frontend/e2e/cost-analysis.spec.ts` exercise scope/currency isolation, reconciled
grouping, credits, forecast overlap, saved views, export, errors, mobile layout,
and accessibility in light and dark themes.
