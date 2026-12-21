# SQL guest signals: DCR additions for SQL Server counters and ERRORLOG

Implementation: `api/sql_guest_signals.py` (read side), `api/sql_posture_store.py`
(`sql_extended_signals`, kind `guest`), Reports → SQL → Efficiency → Guest signals.
Jobs: `python -m api.jobs sql-guest`.

## Why

Flux reads guest signals for SQL hosts from the Log Analytics workspace it
already reads for memory (`FLUX_LOG_ANALYTICS_WORKSPACE_ID`). A typical
Azure Monitor Agent (AMA) baseline DCR collects OS counters only: CPU,
memory, disk, plus Windows events and Linux syslog. Nothing SQL
Server-specific lands in the workspace, so Flux's guest signals degrade
gracefully until these two additions are deployed:

1. **`sqlserver-perf`**: SQL Server performance counters → the `Perf`
   table (same shape as the OS counters, no new table).
2. **`sql-errorlog`**: SQL Server ERRORLOG tail → a custom
   `SQL_ErrorLog_CL` table via a log-file collection source.

Both are **additions to the existing baseline DCRs** (or a third
SQL-scoped DCR associated only to SQL hosts), not replacements. Until
they exist, every guest query returns `unavailable` and the report says
which addition to deploy — see `GUEST_COUNTER_NEEDS` and
`ERRORLOG_TABLE` in `api/sql_guest_signals.py`.

Below, `<windows-dcr>` and `<linux-dcr>` are the baseline DCRs associated
with the SQL hosts, `<resource-group>` is their resource group and
`<workspace>` is the destination Log Analytics workspace.

## 1. SQL Server performance counters

Object names carry the instance (`SQLServer` for the default instance,
`MSSQL$NAME` for named ones), so the counter specifiers use the
instance-qualified form. AMA expands them per host; hosts without SQL
Server simply emit nothing. Flux matches the counters in
`GUEST_COUNTER_NEEDS` by substring, so either object form is read.

Windows (`<windows-dcr>`, `performanceCounters +=`):

```json
{
  "name": "sqlServerPerf60",
  "samplingFrequencyInSeconds": 60,
  "streams": ["Microsoft-Perf"],
  "counterSpecifiers": [
    "\SQLServer:Buffer Manager\Buffer cache hit ratio",
    "\SQLServer:Buffer Manager\Page life expectancy",
    "\SQLServer:General Statistics\User Connections",
    "\SQLServer:SQL Statistics\Batch Requests/sec",
    "\SQLServer:Databases(*)\Transactions/sec",
    "\MSSQL$*:Buffer Manager\Buffer cache hit ratio",
    "\MSSQL$*:Buffer Manager\Page life expectancy",
    "\MSSQL$*:General Statistics\User Connections",
    "\MSSQL$*:SQL Statistics\Batch Requests/sec",
    "\MSSQL$*:Databases(*)\Transactions/sec"
  ]
}
```

Linux (`<linux-dcr>`): the same `sqlServerPerf60` source with the five
default-instance counters in `Object(*)\Counter` form. Named-instance
`MSSQL$*` variants apply to Windows only.

Apply (example — scope the association to SQL hosts afterwards):

```powershell
$dcr = Get-AzDataCollectionRule -ResourceGroupName <resource-group> `
  -Name <windows-dcr>
$perf = $dcr.DataSources.PerformanceCounter + @(@{
  name = "sqlServerPerf60"; samplingFrequencyInSeconds = 60
  streams = @("Microsoft-Perf"); counterSpecifiers = @(
    "SQLServer:Buffer Manager\Buffer cache hit ratio",
    "SQLServer:Buffer Manager\Page life expectancy",
    "SQLServer:General Statistics\User Connections",
    "SQLServer:SQL Statistics\Batch Requests/sec",
    "SQLServer:Databases(*)\Transactions/sec")})
Update-AzDataCollectionRule -ResourceGroupName <resource-group> `
  -Name <windows-dcr> `
  -DataSource $dcr.DataSources # merge $perf in first; verify with a WHAT-IF read
```

Back up the DCR before changing it (`az rest GET` of the rule to a file;
restore with `az rest PUT` of the file).

Expected volume: ~5 extra counters × 60 s on SQL hosts only. Verify with:

```kusto
Perf
| where TimeGenerated > ago(24h)
| where ObjectName startswith "MSSQL" or ObjectName startswith "SQLServer"
| summarize Rows = count() by ObjectName, CounterName
```

## 2. SQL Server ERRORLOG (custom log)

Create the table `SQL_ErrorLog_CL` in `<workspace>` first (columns
`TimeGenerated`, `Host`, `RawMessage`; Analytics plan; 30 d retention is
enough, since Flux reads 7 d).

File source on each SQL host (default-instance path; add named-instance
paths as further `filePatterns`):

- `C:\Program Files\Microsoft SQL Server\MSSQL*\MSSQL\Log\ERRORLOG*`

DCR `logFiles` source (stream `Custom-SQL_ErrorLog` → table
`SQL_ErrorLog_CL`):

```json
{
  "name": "sql-errorlog",
  "streams": ["Custom-SQL_ErrorLog"],
  "filePatterns": [
    "C:\\Program Files\\Microsoft SQL Server\\MSSQL16.MSSQLSERVER\\MSSQL\\Log\\ERRORLOG*"
  ],
  "format": "text",
  "settings": {
    "text": { "recordStartTimestampFormat": "yyyy-MM-dd HH:mm:ss" }
  }
}
```

with a data flow `Custom-SQL_ErrorLog` → destination `centralWorkspace`
whose `transformKql` projects the columns the classifier reads:

```kusto
source | project TimeGenerated, Host = '', RawMessage = RawData
```

Log-file transform scope carries only `TimeGenerated` and `RawData`
(`_ResourceId` and `Computer` fail validation), so `Host` lands empty and
Flux reads the pipeline-added `Computer` column instead
(`summarize_errorlog` accepts `Host` or `Computer`; `collect()` joins
hostnames to ARM ids through the `Heartbeat` computer mapping). After the
first rows land, check which identifier columns the table actually
carries and tighten the transform accordingly. Rows land only on hosts
whose file path matches a pattern.

Flux classifies `RawMessage` locally (`classify_errorlog_message`):
`io_stall`, `deadlock`, `login_storm`, `backup_failure`, `corruption`.
Verdicts: `sick` (any corruption, or ≥3 I/O stalls), `review`
(≥5 deadlocks, ≥20 login failures, any backup failure), else `quiet`.

## 3. What needs no DCR change

Already flowing on a typical baseline DCR and queried as-is:

- `Heartbeat` (agent presence, 24 h window) — deallocated vs agent-dead.
- `Syslog` facility `kern` (OOM-killer rows, 30 d) — the downsize veto.
- `Perf` memory counters — reused for the SQL-host memory context.
- `Event` Application Error / Service Control Manager — crash-loop
  evidence (read from the existing table, allowlisted sources only).

## Rollout order

1. Deploy `sqlserver-perf`. Allow ~15 min for the agent configuration
   refresh, then verify rows are landing with the `Perf` query above.
2. Deploy `sql-errorlog` (table + source + flow). Verify the table's
   actual columns, then tighten the transform.
3. Run `python -m api.jobs sql-guest`; the Efficiency → Guest signals
   card flips from `unavailable` to per-host rows.
