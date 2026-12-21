# SQL guest signals: DCR additions for SQL Server counters and ERRORLOG

Last reviewed: 2026-09-18 (deployed — see Rollout log)
Implementation: `api/sql_guest_signals.py` (read side), `api/sql_posture_store.py`
(`sql_extended_signals`, kind `guest`), Reports → SQL → Efficiency → Guest signals.
Jobs: `python -m api.jobs sql-guest`.

## Rollout log (2026-09-18, by hand with the Azure CLI)

- `prod-ama-windows-baseline-dcr`: appended `sqlServerPerf60` (10 counters,
  default + `MSSQL$*` named instances, 60 s → `Microsoft-Perf`) and the
  `sql-errorlog` text-log source (`ERRORLOG*` for MSSQL15/16 default
  instances) with flow `Custom-SQL_ErrorLog` → `SQL_ErrorLog_CL`.
- `prod-ama-linux-baseline-dcr`: appended `sqlServerPerf60` (5 counters).
- New table `SQL_ErrorLog_CL` (`TimeGenerated`, `Host`, `RawMessage`,
  Analytics plan, 30 d) in `prod-monitoring-westus3-law`.
- Pre-change backups: `C:/Users/user/tmp/dcr-win-backup.json`,
  `dcr-linux-backup.json` (restore with `az rest PUT` of the file).
- Agent config refresh takes ~15 min; ERRORLOG rows land only on hosts
  whose file path matches. Verify with the queries under each heading,
  then run `python -m api.jobs sql-guest`.

## Why

The baseline AMA DCRs (`prod-ama-windows-baseline-dcr`,
`prod-ama-linux-baseline-dcr`) collect OS counters only: CPU, memory,
disk, plus Windows events and Linux syslog. Nothing SQL Server-specific
lands in `prod-monitoring-westus3-law` today, so Flux's guest signals
degrade gracefully until these two additions are deployed:

1. **`sqlserver-perf`**: SQL Server performance counters → the `Perf`
   table (same shape as the OS counters, no new table).
2. **`sql-errorlog`**: SQL Server ERRORLOG tail → a custom
   `SQL_ErrorLog_CL` table via a log-file collection source.

Both are **additions to the existing baseline DCRs** (or a third
SQL-scoped DCR associated only to SQL hosts), not replacements. Until
they exist, every guest query returns `unavailable` and the report says
which addition to deploy — see `GUEST_COUNTER_NEEDS` and
`ERRORLOG_TABLE` in `api/sql_guest_signals.py`.

## 1. SQL Server performance counters

Object names carry the instance (`SQLServer` for the default instance,
`MSSQL$NAME` for named ones), so the counter specifiers use the
instance-qualified form. AMA expands them per host; hosts without SQL
Server simply emit nothing.

Windows (`prod-ama-windows-baseline-dcr`, `performanceCounters +=`):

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

(As applied 2026-09-18 to both baseline DCRs — Windows in `\Object\Counter`
form, Linux in `Object(*)\Counter` form with the five default-instance
counters. Named-instance `MSSQL$*` variants on Windows only.)

Apply (example — scope the association to SQL hosts afterwards):

```powershell
$dcr = Get-AzDataCollectionRule -ResourceGroupName prod-monitoring-westus3-rg `
  -Name prod-ama-windows-baseline-dcr
$perf = $dcr.DataSources.PerformanceCounter + @(@{
  name = "sqlServerPerf60"; samplingFrequencyInSeconds = 60
  streams = @("Microsoft-Perf"); counterSpecifiers = @(
    "SQLServer:Buffer Manager\Buffer cache hit ratio",
    "SQLServer:Buffer Manager\Page life expectancy",
    "SQLServer:General Statistics\User Connections",
    "SQLServer:SQL Statistics\Batch Requests/sec",
    "SQLServer:Databases(*)\Transactions/sec")})
Update-AzDataCollectionRule -ResourceGroupName prod-monitoring-westus3-rg `
  -Name prod-ama-windows-baseline-dcr `
  -DataSource $dcr.DataSources # merge $perf in first; verify with a WHAT-IF read
```

Expected volume: ~5 extra counters × 60 s on SQL hosts only — a fraction
of the 7 OS counters already collected. Verify with:

```kusto
Perf
| where TimeGenerated > ago(24h)
| where ObjectName startswith "MSSQL" or ObjectName startswith "SQLServer"
| summarize Rows = count() by ObjectName, CounterName
```

## 2. SQL Server ERRORLOG (custom log)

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
(verified live: `_ResourceId` and `Computer` both fail validation), so
`Host` lands empty for now and Flux reads the pipeline-added `Computer`
column instead (`summarize_errorlog` accepts `Host` or `Computer`;
`collect()` joins hostnames to ARM ids through the `Heartbeat`
computer mapping). After the first rows land, check which identifier
columns the table actually carries and tighten this accordingly.

Flux classifies `RawMessage` locally (`classify_errorlog_message`):
`io_stall`, `deadlock`, `login_storm`, `backup_failure`, `corruption`.
Verdicts: `sick` (any corruption, or ≥3 I/O stalls), `review`
(≥5 deadlocks, ≥20 login failures, any backup failure), else `quiet`.

## 3. What needs no DCR change

Already flowing on the baseline DCRs and queried as-is:

- `Heartbeat` (agent presence, 24 h window) — deallocated vs agent-dead.
- `Syslog` facility `kern` (OOM-killer rows, 30 d) — the downsize veto.
- `Perf` memory counters — reused for the SQL-host memory context.
- `Event` Application Error / Service Control Manager — crash-loop
  evidence (read from the existing table, allowlisted sources only).

## Rollout order

1. ~~Deploy `sqlserver-perf`~~ — done 2026-09-18 on both baseline DCRs.
   Verify rows are landing (allow ~15 min for agent refresh):
2. ~~Deploy `sql-errorlog`~~ — done 2026-09-18 (table + source + flow).
   Verify the table's actual columns, then tighten the transform.
3. Run `python -m api.jobs sql-guest`; the Efficiency → Guest signals
   card flips from `unavailable` to per-host rows.
