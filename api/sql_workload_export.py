"""SQL workload workbook: the Reports > SQL page as a governed .xlsx.

Same restrained executive hierarchy as ``executive_export`` (title, subtitle,
dark header rows, money formats), one sheet per report section plus a Method
sheet. The workbook presents ``sql_workload_report.build_report``; it never
computes anything of its own.
"""
from __future__ import annotations

from datetime import date
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.worksheet.worksheet import Worksheet

from .executive_export import _SECTION_FONT, _autosize, _header_row, _sheet_title

SHEETS = ("Summary", "SQL VMs", "Azure SQL", "Arc SQL", "Opportunities", "Posture", "Utilization", "Protection", "Guest Signals", "Method")
_POSTURE_EVENT_ROWS = 500
_MONEY_CENTS = "#,##0.00"
_HOURS = "#,##0.0"


def workbook_filename(today: date) -> str:
    return f"flux-sql-workloads-{today.isoformat()}.xlsx"


def _text(value: Any) -> Any:
    """Strings stay strings (never a formula); numbers stay numbers."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (int, float)):
        return value
    return str(value)


def _money(cell: Any, value: Any) -> None:
    if value is None:
        cell.value = "n/a"
        return
    cell.value = float(value)
    cell.number_format = _MONEY_CENTS


def _label_rows(sheet: Worksheet, row: int, rows: list[tuple[str, Any]], money: bool = False) -> int:
    for label, value in rows:
        sheet.cell(row=row, column=1, value=label)
        cell = sheet.cell(row=row, column=2)
        if money:
            _money(cell, value)
        else:
            cell.value = _text(value)
        row += 1
    return row


def _section(sheet: Worksheet, row: int, title: str) -> int:
    cell = sheet.cell(row=row, column=1, value=title)
    cell.font = _SECTION_FONT
    return row + 1


def _summary_sheet(sheet: Worksheet, report: dict[str, Any]) -> None:
    counts = report["counts"]
    cost = report["cost"]
    currency = report.get("currency") or ""
    row = _sheet_title(
        sheet,
        "SQL workloads",
        f"As of {report.get('asOf', '')} · currency {currency or 'n/a'} · method {report['method']['version']}",
    )
    row = _section(sheet, row, "Estate")
    row = _label_rows(
        sheet,
        row,
        [
            ("SQL virtual machines", counts["sqlVms"]),
            ("  found by the *sql* name rule", counts["vmSignals"]["ruleReachable"]),
            ("  found only by registration or image (seed override)", counts["vmSignals"]["seedOnly"]),
            ("SQL IaaS registrations", counts["sqlVmRegistrations"]),
            ("Azure SQL servers", counts["azureSqlServers"]),
            ("Azure SQL databases", counts["azureSqlDatabases"]),
            ("Azure SQL managed instances", counts["azureSqlManagedInstances"]),
            ("Arc-enabled SQL instances", counts["arcSqlInstances"]),
            ("Arc-enabled SQL databases", counts["arcSqlDatabases"]),
            ("Attached disks and NICs", counts["dependencies"]),
            ("Total SQL resources", counts["total"]),
        ],
    )
    row = _section(sheet, row + 1, "Actual cost")
    row = _label_rows(
        sheet,
        row,
        [
            (f"Month to date ({cost.get('mtdPeriodStart') or '?'} to {cost.get('mtdPeriodEnd') or '?'})", cost["actualM2DCost"]),
            (f"Last month ({cost['lastMonthStart']} to {cost['lastMonthEnd']})", cost["actualLastMonthCost"]),
            ("Monthly run rate (projection)", cost["actualMonthlyCostRunRate"]),
            ("  SQL VMs (month to date)", cost["byKind"]["sqlVms"]),
            ("  Azure SQL (month to date)", cost["byKind"]["azureSql"]),
            ("  Arc SQL (month to date)", cost["byKind"]["arcSql"]),
            ("  Attached disks and NICs (month to date)", cost["dependenciesM2DCost"]),
        ],
        money=True,
    )
    licence = report["licence"]
    row = _section(sheet, row + 1, "SQL licence mix (SQL VMs)")
    row = _label_rows(sheet, row, [(key, value) for key, value in licence["mix"].items()])
    charges = licence["sqlLicenceCharges"]
    for label, window in (("month to date", charges.get("monthToDate")), ("last month", charges.get("lastMonth"))):
        if window:
            row = _label_rows(
                sheet,
                row,
                [
                    (f"PAYG SQL licence charges on the bill, {label}", window["total"]),
                    (f"  attributed to SQL VMs ({window['vmsCharged']} VMs)", window["attributedToSqlVms"]),
                    ("  on resources outside the SQL set", window["outsideSqlVms"]),
                ],
                money=True,
            )
        else:
            row = _label_rows(sheet, row, [(f"PAYG SQL licence charges on the bill, {label}", "n/a (no FOCUS data)")])
    row = _label_rows(
        sheet,
        row,
        [
            ("Windows VMs with Azure Hybrid Benefit", licence["windowsAhb"]["enabled"]),
            ("Windows VMs without Azure Hybrid Benefit", licence["windowsAhb"]["notEnabled"]),
        ],
    )
    row = _section(sheet, row + 1, "Editions (SQL VMs)")
    row = _label_rows(sheet, row, [(key, value) for key, value in report["editions"].items()] or [("None", 0)])
    tag = report["virtualTag"]
    row = _section(sheet, row + 1, "Virtual tag")
    row = _label_rows(
        sheet,
        row,
        [
            ("Dimension = value", f"{tag['dimension']} = {tag['value']}"),
            ("Configured (active rules)", f"{'Yes' if tag['configured'] else 'No'} ({tag['activeRules']})"),
            ("SQL resources tagged", tag["taggedCount"]),
            ("SQL resources not tagged", tag["untaggedCount"]),
        ],
    )
    summary = report["opportunitySummary"]
    row = _section(sheet, row + 1, "Opportunities")
    row = _label_rows(
        sheet,
        row,
        [
            ("Opportunities on SQL resources", summary["count"]),
            ("  open", summary["open"]),
            ("  acknowledged", summary["acknowledged"]),
        ],
    )
    row = _label_rows(sheet, row, [("  estimated monthly savings", summary["estimatedMonthlySavings"])], money=True)
    if report.get("limitations"):
        row = _section(sheet, row + 1, "Limitations")
        for line in report["limitations"]:
            sheet.cell(row=row, column=1, value=line)
            row += 1
    _autosize(sheet, {1: 58, 2: 24})


def _table_sheet(
    sheet: Worksheet,
    title: str,
    subtitle: str,
    headers: list[str],
    rows: list[list[Any]],
    formats: dict[int, str],
    widths: dict[int, int],
) -> None:
    row = _sheet_title(sheet, title, subtitle)
    row = _header_row(sheet, row, headers)
    if not rows:
        sheet.cell(row=row, column=1, value="No resources.")
    for values in rows:
        for column, value in enumerate(values, start=1):
            cell = sheet.cell(row=row, column=column, value=_text(value))
            fmt = formats.get(column)
            if fmt and isinstance(value, (int, float)) and not isinstance(value, bool):
                cell.number_format = fmt
        row += 1
    sheet.freeze_panes = sheet.cell(row=6, column=1)
    _autosize(sheet, widths)


def _vm_rows(report: dict[str, Any]) -> list[list[Any]]:
    rows = []
    for item in report["vms"]:
        rightsizing = item.get("rightsizing") or {}
        tiering = item.get("diskTiering") or {}
        hours = item.get("onHours7d") or {}
        rows.append(
            [
                item["name"], item.get("vmSize", ""), item["region"], item["subscriptionName"],
                item["resourceGroup"], item["edition"], item["licence"], item.get("osLicence", ""),
                item["version"], item["image"], ", ".join(item.get("signals") or []),
                item.get("powerState", ""), item["actualM2DCost"], item["actualLastMonthCost"],
                item["actualMonthlyCostRunRate"], item.get("sqlLicenceM2DCost"),
                rightsizing.get("status", ""), rightsizing.get("targetSku", ""),
                rightsizing.get("estimatedMonthlySaving"), tiering.get("monthlySavings"),
                item.get("autoSchedule", ""), hours.get("onHours"), hours.get("coverageHours"),
                item.get("dependencies", 0), item["resourceId"],
            ]
        )
    return rows


def _azure_rows(report: dict[str, Any]) -> list[list[Any]]:
    return [
        [
            item.get("serverName", ""), item["name"], item["kind"], item.get("sku", ""), item.get("tier", ""),
            item.get("objective", ""), item["region"], item["subscriptionName"], item["resourceGroup"],
            item.get("status", ""), item["actualM2DCost"], item["actualLastMonthCost"],
            item["actualMonthlyCostRunRate"], item["resourceId"],
        ]
        for item in report["azureSql"]
    ]


def _arc_rows(report: dict[str, Any]) -> list[list[Any]]:
    return [
        [
            item.get("instanceName", ""), item.get("hostName", ""), item["edition"], item["version"],
            item["licence"], item.get("databases", 0), item.get("status", ""), item["region"],
            item["subscriptionName"], item["resourceGroup"], item["actualM2DCost"], item["resourceId"],
        ]
        for item in report["arcSql"]
    ]


def _opportunity_rows(report: dict[str, Any]) -> list[list[Any]]:
    return [
        [
            item["title"], item["kind"], item["source"], item["category"], item["impact"], item["confidence"],
            item["resourceName"], item["estimatedMonthlySavings"], item["savingsCurrency"],
            item["acknowledgementStatus"] or "open", item["acknowledgedBy"], item["lifecycleStatus"], item["resourceId"],
        ]
        for item in report["opportunities"]
    ]


def _header(sheet: Worksheet, row: int, headers: list[str]) -> int:
    return _header_row(sheet, row, headers)


def _write_rows(sheet: Worksheet, row: int, rows: list[list[Any]], empty: str) -> int:
    if not rows:
        sheet.cell(row=row, column=1, value=empty)
        return row + 1
    for values in rows:
        for column, value in enumerate(values, start=1):
            sheet.cell(row=row, column=column, value=_text(value))
        row += 1
    return row


def _posture_sheet(sheet: Worksheet, report: dict[str, Any]) -> None:
    """Server exposure and identity, Advisor beyond cost, activity log: one sheet."""
    section = report.get("posture") or {}
    summary = section.get("summary") or {}
    advisor = summary.get("advisor") or {}
    activity = summary.get("activity") or {}
    status = section.get("status") or "not_collected"
    row = _sheet_title(
        sheet,
        "SQL posture",
        f"Status {status} · collected {section.get('collectedAt') or 'never'} · activity collected "
        f"{section.get('activityCollectedAt') or 'never'} · {section.get('method', {}).get('version', '')}",
    )
    row = _section(sheet, row, "Summary")
    row = _label_rows(
        sheet,
        row,
        [
            ("Azure SQL servers with posture", summary.get("servers", 0)),
            ("  public network access enabled", summary.get("publicAccess", 0)),
            ("  no TLS minimum", summary.get("noTlsMinimum", 0)),
            ("  SQL authentication still enabled", summary.get("sqlAuthEnabled", 0)),
            ("  external Entra administrators", summary.get("externalAdmins", 0)),
            ("  no Entra administrator", summary.get("noEntraAdmin", 0)),
            ("  firewall allows all Azure services (0.0.0.0)", summary.get("allowAzureServices", 0)),
            ("  firewall rule open to the internet", summary.get("openInternet", 0)),
            ("  outbound network access unrestricted", summary.get("outboundUnrestricted", 0)),
            ("  with a private endpoint", summary.get("withPrivateEndpoint", 0)),
            ("Advisor recommendations on SQL resources", advisor.get("total", 0)),
            ("  Security, high impact", advisor.get("securityHigh", 0)),
            ("  High availability, high impact", advisor.get("highAvailabilityHigh", 0)),
            *[(f"  {category}", count) for category, count in (advisor.get("byCategory") or {}).items()],
            (f"Activity events, last {activity.get('days', 30)} days", activity.get("events", 0)),
            ("  distinct callers", activity.get("callers", 0)),
            ("  resources with activity", activity.get("resources", 0)),
        ],
    )
    row = _section(sheet, row + 1, "Azure SQL servers: exposure and identity")
    row = _header(
        sheet,
        row,
        [
            "Server", "Subscription", "Resource group", "Region", "Public network access", "TLS minimum",
            "Outbound restricted", "Private endpoints", "Firewall rules", "Allow Azure services rule",
            "Open-to-internet rules", "Entra administrator", "Administrator type", "External admin",
            "Entra-only authentication", "Flags", "Sources", "Errors", "Collected", "Resource ID",
        ],
    )
    servers = []
    for item in section.get("servers") or []:
        admin = item.get("entraAdmin") or {}
        aad = item.get("azureADOnlyAuthentication")
        servers.append(
            [
                item.get("name", ""), item.get("subscriptionName", ""), item.get("resourceGroup", ""), item.get("region", ""),
                item.get("publicNetworkAccess", "") or "n/a", item.get("minimalTlsVersion", "") or "not set",
                item.get("restrictOutboundNetworkAccess", "") or "n/a", item.get("privateEndpoints", 0),
                item.get("firewallRuleCount") if item.get("firewallRuleCount") is not None else "n/a",
                bool(item.get("allowAzureServicesRule")), item.get("openInternetRules", 0),
                admin.get("login", "") or "none", admin.get("principalType", ""), bool(item.get("externalAdmin")),
                "n/a" if aad is None else bool(aad), "; ".join(item.get("flagLabels") or []),
                ", ".join(f"{key}={value}" for key, value in (item.get("sources") or {}).items()),
                "; ".join(item.get("errors") or []), item.get("collectedAt", ""), item.get("resourceId", ""),
            ]
        )
    row = _write_rows(sheet, row, servers, "No server posture collected.")
    row = _section(sheet, row + 1, "Firewall rules")
    row = _header(sheet, row, ["Server", "Rule", "Start IP", "End IP", "Flag"])
    rules = []
    for item in section.get("servers") or []:
        for rule in item.get("firewallRules") or []:
            flag = ""
            if (rule.get("startIpAddress"), rule.get("endIpAddress")) == ("0.0.0.0", "0.0.0.0"):
                flag = "Allow Azure services"
            elif (rule.get("startIpAddress"), rule.get("endIpAddress")) == ("0.0.0.0", "255.255.255.255"):
                flag = "Open to the internet"
            rules.append([item.get("name", ""), rule.get("name", ""), rule.get("startIpAddress", ""), rule.get("endIpAddress", ""), flag])
    row = _write_rows(sheet, row, rules, "No firewall rules.")
    row = _section(sheet, row + 1, "Advisor recommendations on SQL resources (all categories)")
    row = _header(
        sheet, row,
        ["Category", "Impact", "Resource", "Problem", "Solution", "Subscription", "Last updated", "Learn more", "Resource ID"],
    )
    row = _write_rows(
        sheet,
        row,
        [
            [
                item.get("category", ""), item.get("impact", ""), item.get("resourceName", ""), item.get("problem", ""),
                item.get("solution", ""), item.get("subscriptionName", ""), item.get("lastUpdated", "") or "",
                item.get("learnMoreLink", ""), item.get("resourceId", ""),
            ]
            for item in section.get("advisorItems") or []
        ],
        "No Advisor recommendations on SQL resources.",
    )
    activity_section = section.get("activity") or {}
    row = _section(sheet, row + 1, f"Activity log, last {activity.get('days', 30)} days: operations")
    row = _header(sheet, row, ["Operation", "Events"])
    row = _write_rows(sheet, row, [[item["operation"], item["count"]] for item in activity_section.get("operations") or []], "No activity.")
    row = _section(sheet, row + 1, "Activity log: callers")
    row = _header(sheet, row, ["Caller", "Events"])
    row = _write_rows(sheet, row, [[item["caller"], item["count"]] for item in activity_section.get("byCaller") or []], "No activity.")
    events = activity_section.get("events") or []
    row = _section(sheet, row + 1, f"Activity log: events (newest {min(len(events), _POSTURE_EVENT_ROWS)} of {len(events)})")
    row = _header(sheet, row, ["Timestamp", "Operation", "Status", "Caller", "Resource", "Correlation ID", "Category", "Level", "Resource ID"])
    row = _write_rows(
        sheet,
        row,
        [
            [
                item.get("timestamp", ""), item.get("operation", ""), item.get("status", ""), item.get("caller", ""),
                str(item.get("resourceId", "")).rsplit("/", 1)[-1], item.get("correlationId", ""),
                item.get("category", ""), item.get("level", ""), item.get("resourceId", ""),
            ]
            for item in events[:_POSTURE_EVENT_ROWS]
        ],
        "No activity.",
    )
    _autosize(sheet, {1: 40, 2: 24, 3: 22, 4: 40, 5: 40, 6: 16, 7: 18, 8: 14, 9: 60, 10: 16, 11: 14, 12: 30, 13: 14, 14: 12, 15: 14, 16: 50, 17: 40, 18: 30, 19: 22, 20: 60})


def _utilization_sheet(sheet: Worksheet, report: dict[str, Any]) -> None:
    """PaaS utilization, pool candidates and storage runway: one sheet."""
    section = report.get("utilization") or {}
    counts = section.get("counts") or {}
    row = _sheet_title(
        sheet,
        "SQL PaaS utilization",
        f"{len(section.get('databases') or [])} databases and managed instances · "
        f"{counts.get('idle', 0)} idle · {counts.get('hot', 0)} hot · {counts.get('unknown', 0)} unknown evidence",
    )
    row = _section(sheet, row, "Databases and managed instances")
    row = _header(
        sheet, row,
        ["Database", "Server", "Status", "CPU P95 %", "DTU P95 %", "Storage %", "Coverage %", "Reason", "Resource ID"],
    )
    rows = []
    for item in section.get("databases") or []:
        reasons = item.get("reasons") or []
        rows.append([
            item.get("name", ""), item.get("serverName", ""), item.get("status", ""),
            item.get("cpuP95"), item.get("dtuP95"), item.get("storagePct"),
            item.get("coveragePercent"), reasons[0] if reasons else "", item.get("resourceId", ""),
        ])
    row = _write_rows(sheet, row, rows, "No PaaS metrics collected yet — run python -m api.jobs sql-paas.")
    pools = section.get("poolCandidates") or []
    row = _section(sheet, row + 1, "Elastic-pool candidates")
    row = _header(sheet, row, ["Server", "Databases", "Combined DTU P95", "Rationale"])
    row = _write_rows(
        sheet, row,
        [[item.get("serverName", ""), ", ".join(item.get("databases") or []),
          item.get("combinedDtuP95"), item.get("rationale", "")] for item in pools],
        "No pool candidates.",
    )
    runway = section.get("storageRunway") or []
    row = _section(sheet, row + 1, "Storage runway")
    row = _header(sheet, row, ["Database", "Now %", "Growth %/day", "Days to full", "Band"])
    row = _write_rows(
        sheet, row,
        [[item.get("name", ""), item.get("currentPct"), item.get("slopePctPerDay"),
          item.get("daysToFull"), item.get("label", "")] for item in runway],
        "No runway projections.",
    )
    _autosize(sheet, {1: 30, 2: 24, 3: 10, 4: 10, 5: 10, 6: 10, 7: 10, 8: 60, 9: 60})


def _protection_sheet(sheet: Worksheet, report: dict[str, Any]) -> None:
    """Licence, data protection, resilience and VM disk caching: one sheet."""
    license_section = report.get("license") or {}
    protection = report.get("protection") or {}
    summary = protection.get("summary") or {}
    row = _sheet_title(
        sheet, "SQL protection",
        f"{summary.get('servers', 0)} servers assessed · PAYG to review {license_section.get('paygCount', 0)} · "
        f"unregistered VMs {license_section.get('unregisteredCount', 0)}",
    )
    row = _section(sheet, row, "Licence posture")
    payg = license_section.get("payg") or []
    row = _header(sheet, row, ["PAYG registration", "Resource ID"])
    row = _write_rows(
        sheet, row,
        [[item.get("name") or item.get("resourceId", ""), item.get("resourceId", "")] for item in payg],
        "No PAYG registrations.",
    )
    unregistered = license_section.get("unregisteredVms") or []
    row = _section(sheet, row + 1, "SQL VMs without a registration (no AHUB path)")
    row = _write_rows(sheet, row, [[vm] for vm in unregistered], "Every SQL VM is registered.")
    row = _section(sheet, row + 1, "Data protection and resilience per server")
    row = _header(
        sheet, row,
        ["Server", "Databases", "Defender", "VA scans", "Failover groups", "TDE", "PITR days",
         "LTR", "Flags"],
    )
    rows = []
    for item in protection.get("servers") or []:
        dbs = item.get("databases") or []
        rows.append([
            item.get("name", ""),
            ", ".join(db.get("name", "") for db in dbs),
            item.get("defenderState") or "n/a",
            {True: "On", False: "Off"}.get(item.get("vaScansEnabled"), "n/a"),
            ", ".join(item.get("failoverGroups") or []) or "none",
            ", ".join(sorted(str(db.get("tdeStatus") or "?") for db in dbs)) or "n/a",
            ", ".join(str(db.get("pitrDays")) for db in dbs if db.get("pitrDays") is not None) or "n/a",
            ", ".join(db.get("longTermRetention") or "none" for db in dbs) or "n/a",
            ", ".join(item.get("flags") or []),
        ])
    row = _write_rows(sheet, row, rows, "No protection detail collected yet.")
    disks = report.get("vmDisks") or []
    row = _section(sheet, row + 1, "SQL VM disk caching vs best practice")
    row = _header(sheet, row, ["VM", "Disk", "LUN", "Setting", "Expected", "Flag"])
    row = _write_rows(
        sheet, row,
        [[str(item.get("vmId", "")).rsplit("/", 1)[-1], item.get("disk", ""), item.get("lun", ""),
          item.get("setting", ""), item.get("expected", ""), item.get("flag", "")] for item in disks],
        "No caching violations.",
    )
    _autosize(sheet, {1: 28, 2: 36, 3: 12, 4: 12, 5: 24, 6: 12, 7: 12, 8: 12, 9: 44})


def _guest_sheet(sheet: Worksheet, report: dict[str, Any]) -> None:
    """LAW guest signals per SQL host: one sheet."""
    section = report.get("guest") or {}
    hosts = section.get("hosts") or []
    row = _sheet_title(
        sheet, "SQL guest signals",
        f"{section.get('hostCount', 0)} hosts · {section.get('vetoes', 0)} OOM vetoes · "
        f"{section.get('sick', 0)} sick ERRORLOG hosts",
    )
    row = _header(
        sheet, row,
        ["Host", "Heartbeat", "SQL counters", "Counter samples", "OOM hits", "ERRORLOG verdict",
         "ERRORLOG counts", "Resource ID"],
    )
    rows = []
    for host in hosts:
        counters = host.get("guestCounters") or {}
        oom = host.get("oom") or {}
        errors = host.get("errorlog") or {}
        counts = errors.get("counts") or {}
        rows.append([
            str(host.get("resourceId", "")).rsplit("/", 1)[-1],
            (host.get("heartbeat") or {}).get("status", ""),
            ", ".join(counters.get("counters") or []) or (counters.get("status") or ""),
            counters.get("samples"),
            oom.get("hits"),
            errors.get("status", ""),
            ", ".join(f"{key} {value}" for key, value in counts.items() if value) or "",
            host.get("resourceId", ""),
        ])
    _write_rows(sheet, row, rows, "No guest signals collected yet — run python -m api.jobs sql-guest.")
    _autosize(sheet, {1: 28, 2: 12, 3: 40, 4: 12, 5: 10, 6: 12, 7: 44, 8: 60})


def _method_sheet(sheet: Worksheet, report: dict[str, Any]) -> None:
    method = report["method"]
    row = _sheet_title(sheet, "Method", "How the SQL workload report is built (docs/SQL-WORKLOADS.md)")
    for label, text in (
        ("Method version", method["version"]),
        ("Classifier", method["classifier"]),
        ("Cost fields", method["costs"]),
        ("SQL licence charges", method["licenceCharges"]),
        ("Powered-on hours", method["onHours"]),
        ("Posture", method.get("posture", "")),
        ("Generated", report.get("generatedAt", "")),
    ):
        sheet.cell(row=row, column=1, value=label).font = Font(name="Aptos", bold=True)
        sheet.cell(row=row, column=2, value=text)
        row += 1
    _autosize(sheet, {1: 24, 2: 120})


def build_sql_workload_workbook(report: dict[str, Any]) -> bytes:
    book = Workbook()
    summary = book.active
    summary.title = SHEETS[0]
    _summary_sheet(summary, report)
    money = _MONEY_CENTS
    _table_sheet(
        book.create_sheet(SHEETS[1]),
        "SQL virtual machines",
        f"{len(report['vms'])} VMs · cost in {report.get('currency') or 'n/a'} · {report['method']['version']}",
        [
            "VM", "Size", "Region", "Subscription", "Resource group", "Edition", "SQL licence",
            "OS licence", "Version", "Image", "Signals", "Power state", "Actual cost (month to date)",
            "Actual cost (last month)", "Actual monthly run rate", "SQL licence charges (month to date)",
            "Right-sizing status", "Right-sizing target", "Right-sizing monthly saving",
            "Disk tiering monthly saving", "AutoSchedule", "On hours (7 days)", "Coverage hours (7 days)",
            "Attached disks and NICs", "Resource ID",
        ],
        _vm_rows(report),
        {13: money, 14: money, 15: money, 16: money, 19: money, 20: money, 22: _HOURS, 23: _HOURS},
        {1: 28, 2: 16, 3: 14, 4: 22, 5: 22, 6: 12, 7: 12, 8: 16, 9: 10, 10: 36, 11: 22, 12: 12,
         13: 18, 14: 18, 15: 18, 16: 20, 17: 16, 18: 18, 19: 16, 20: 16, 21: 14, 22: 12, 23: 14, 24: 12, 25: 60},
    )
    _table_sheet(
        book.create_sheet(SHEETS[2]),
        "Azure SQL",
        f"{len(report['azureSql'])} servers, databases and managed instances",
        [
            "Server", "Resource", "Kind", "SKU", "Tier", "Service objective", "Region", "Subscription",
            "Resource group", "Status", "Actual cost (month to date)", "Actual cost (last month)",
            "Actual monthly run rate", "Resource ID",
        ],
        _azure_rows(report),
        {11: money, 12: money, 13: money},
        {1: 24, 2: 28, 3: 24, 4: 14, 5: 16, 6: 18, 7: 14, 8: 22, 9: 22, 10: 12, 11: 18, 12: 18, 13: 18, 14: 60},
    )
    _table_sheet(
        book.create_sheet(SHEETS[3]),
        "Arc-enabled SQL",
        f"{len(report['arcSql'])} instances",
        [
            "Instance", "Host", "Edition", "Version", "Licence", "Databases", "Status", "Region",
            "Subscription", "Resource group", "Actual cost (month to date)", "Resource ID",
        ],
        _arc_rows(report),
        {11: money},
        {1: 28, 2: 24, 3: 12, 4: 24, 5: 10, 6: 10, 7: 12, 8: 14, 9: 22, 10: 22, 11: 18, 12: 60},
    )
    _table_sheet(
        book.create_sheet(SHEETS[4]),
        "Opportunities on SQL resources",
        f"{len(report['opportunities'])} opportunities, open and acknowledged",
        [
            "Opportunity", "Kind", "Source", "Category", "Impact", "Confidence", "Resource",
            "Estimated monthly savings", "Currency", "Acknowledgement", "Acknowledged by", "Lifecycle", "Resource ID",
        ],
        _opportunity_rows(report),
        {8: money},
        {1: 44, 2: 26, 3: 14, 4: 16, 5: 10, 6: 10, 7: 28, 8: 18, 9: 10, 10: 16, 11: 18, 12: 12, 13: 60},
    )
    _posture_sheet(book.create_sheet(SHEETS[5]), report)
    _utilization_sheet(book.create_sheet(SHEETS[6]), report)
    _protection_sheet(book.create_sheet(SHEETS[7]), report)
    _guest_sheet(book.create_sheet(SHEETS[8]), report)
    _method_sheet(book.create_sheet(SHEETS[9]), report)
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()
