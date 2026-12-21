# Financial planning forecast method

Implementation: `api/forecasting.py` (`post-migration-run-rate-v1` primary, `seasonal-yoy-comparison-v1` comparison)
Operational state: budget groups and assumptions on the operational plane; `daily_cost_history` / `monthly_cost_history` on the analytical plane

## Primary method

Financial Planning uses `post-migration-run-rate-v1` as the executive fiscal-year forecast.

The forecast:

- carries completed months through as actuals;
- estimates the in-progress month from the current-month estimate when available;
- uses the average of the three most recent complete months as the run-rate for future months;
- applies the user-recorded monthly growth assumption, if any;
- subtracts planned right-sizing savings only when explicitly enabled in assumptions;
- calculates uncertainty bands from backtesting the same trailing-mean rule and widens them with forecast distance.

This is intentionally not a comparison against an earlier operating model (for example, before a data-center-to-cloud migration). It estimates the estate's current operating trajectory from recent months, which is the decision-relevant baseline for future rightsizing, reservations, savings plans, and other approved actions.

```mermaid
flowchart LR
    Monthly["monthly_cost_history\n(analytical plane)"] --> FY{"FY frame\n(api/forecasting.py)"}
    FY --> RunRate["Trailing 3-month\nrun-rate mean"]
    RunRate --> Growth["+ growth assumption\n− planned savings (if enabled)"]
    Growth --> Bands["Uncertainty bands\n(backtest + distance widening)"]
    Bands --> Outlook["FY outlook\nactuals + forecast + variance"]
```

## Two-plane note

- `monthly_cost_history` and `daily_cost_history` are analytical (DuckDB, snapshot-published via `analytics_publications`). Web reads the last approved snapshot; the writer alone holds the mutable file.
- Budget groups, growth assumptions, and planned-savings flags are operational (PostgreSQL / operational DuckDB) and survive snapshot restores.
- A stale or missing analytical snapshot means the forecast is computed from the last approved ledger — the UI discloses the ledger's as-of date and does not silently fall back to an older growth assumption.

## Seasonal comparison

The seasonal method is retained as `seasonal-yoy-comparison-v1` (`api/forecasting.py: FY_SEASONAL_METHOD_VERSION`). It uses the same month from the prior year, scaled by a trailing year-over-year factor, with a trailing-mean fallback. It is returned as `seasonalComparison` for context only and is not used for the executive total, chart, budget variance, or planning pulse.

The UI labels this comparison as "not used for executive forecast," and the exported assumptions sheet includes its FY total as a reference value.

## Why the run-rate is primary

A year-over-year seasonal model compares current months with the same months a year earlier. When the estate's operating model changed within that year (for example, a migration from a data center to the cloud), prior-year values describe a different operating model and produce large artificial declines that are hard to explain. A trailing run-rate is more honest while the estate is still establishing a stable cloud baseline.

## Daily forecast

`forecast_daily_cost` in the same module powers the cost-summary trend forecast (30-day and calendar-month horizon). The caller excludes the most recent `FLUX_COST_ANOMALY_LATENCY_DAYS` (default 2) billing-finalization days before forecasting; the forecast is therefore not a restatement of in-flight billing.

## Limitations and review points

The run-rate is not a causal savings forecast. It does not claim that spending will fall without an approved action. It also remains sensitive to an incomplete cost-history backfill, migration activity in the trailing window, one-time projects, and the selected monthly growth or planned-savings assumptions. Coverage warnings and recorded assumptions remain part of the forecast response and export.

Credits, refunds, and corrections are currently clamped to zero in the daily/monthly forecast model; they are therefore not projected. Forecast gross vs. net separation is a tracked enhancement.

Anomaly-flagged spikes inside the trailing 3-month window can inflate the run-rate; operators should cross-check the cost-anomaly report before locking a forecast.
