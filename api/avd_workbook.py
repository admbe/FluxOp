"""Virtual Desktop estate workbook: GET /api/avd/report.

One governed .xlsx for the people who decide what the desktop estate costs
and what to do about it, in the house style of the executive (financial
planning) and disk-tiering workbooks (``api/executive_export.py``): title
rows, header band, fonts, fills and number formats. Every figure comes from
the builders the Virtual Desktop page itself calls -- the estate view, the
pool cost view, utilization and session hosts -- under the same filters, so
the workbook and the screen cannot disagree. It writes values, not formulas,
and calculates nothing the page does not.

Sheets: Summary (headline, the component stack, reductions, demand, method,
limitations), Host pools, Profile storage, Shared resources, Daily cost (with
the chart), Demand & licensing, Users, Session hosts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
from io import BytesIO
from typing import Any, Callable

from openpyxl import Workbook
from openpyxl.chart import BarChart, LineChart, Reference
from openpyxl.formatting.rule import ColorScaleRule
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from . import avd_cost, avd_estate
from . import avd_report as report
from .executive_export import (
    _INFO_FILL,
    _PERCENT,
    _SECTION_FONT,
    _SUBTITLE_FONT,
    _SUBTLE_FILL,
    _UNDER_FILL,
    _WARN_FILL,
    _autosize,
    _axis_label_text,
    _header_row,
    _sheet_title,
    _show_axes,
)

SHEETS: tuple[str, ...] = (
    "Summary", "Host pools", "Profile storage", "Shared resources", "Daily cost",
    "Demand & licensing", "Users", "Session hosts",
)
_DECIMAL = "#,##0.00"
_COUNT = "#,##0"
_WRAP = Alignment(wrap_text=True, vertical="top")
_BOLD = Font(bold=True)
Getter = Callable[[Mapping[str, Any]], Any]
Column = tuple[str, Getter, str | None, int]


def workbook_filename(generated: date) -> str:
    return f"flux-avd-estate-{generated:%Y-%m-%d}.xlsx"


def _money_format(currency: str | None) -> str:
    code = (currency or "USD").upper()
    return "$#,##0" if code == "USD" else f'#,##0 "{code}"'


def _text(value: Any) -> Any:
    # openpyxl stores a string starting with "=" as a formula.
    if isinstance(value, (list, tuple, set)):
        value = "; ".join(str(item) for item in value)
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return f"'{value}"
    return value


def _fraction(value: Any) -> float | None:
    """A 0-100 percentage as the fraction Excel's percent format expects."""
    return float(value) / 100.0 if isinstance(value, (int, float)) else None


def _field(key: str) -> Getter:
    return lambda record: record.get(key)


def _write_table(sheet: Worksheet, row: int, columns: Sequence[Column], records: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
    """Header band plus one row per record; returns (first data row, last row)."""
    header_row = row
    first = _header_row(sheet, header_row, [column[0] for column in columns])
    for index in range(1, len(columns) + 1):
        sheet.cell(row=header_row, column=index).alignment = Alignment(wrap_text=True, vertical="center")
    sheet.row_dimensions[header_row].height = 30
    current = first
    for record in records:
        for index, (_header, getter, number_format, _width) in enumerate(columns, start=1):
            value = getter(record)
            cell = sheet.cell(row=current, column=index, value=_text(value))
            if number_format and isinstance(value, (int, float)):
                cell.number_format = number_format
        current += 1
    last = max(first, current - 1)
    if current > first:
        sheet.auto_filter.ref = f"A{header_row}:{get_column_letter(len(columns))}{last}"
    _autosize(sheet, {index: column[3] for index, column in enumerate(columns, start=1)})
    return first, last


def _subtitle(estate: Mapping[str, Any]) -> str:
    window = estate.get("window") or {}
    return (
        f"Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC} · window {window.get('start')} to {window.get('end')} "
        f"({window.get('days')} complete billed days) · currency {estate.get('currency') or 'USD'} · amortized cost · "
        "produced by FluxFinOps governed reporting"
    )


def _no_users(record: Mapping[str, Any]) -> str:
    """"yes" when a pool's lack of users was measured; "unmeasured" when it
    recorded none but coverage cannot confirm it (never proposed for retirement)."""
    if record.get("idle"):
        return "yes"
    if record.get("idleUnmeasured"):
        return "unmeasured"
    return ""


def _method_notes(estate: Mapping[str, Any]) -> list[str]:
    window = estate.get("window") or {}
    summary = estate.get("summary") or {}
    return [
        "1. Cost: Azure Cost Management daily history at resource level, amortized (a reservation spread over its term), "
        f"for {window.get('start')} to {window.get('end')}, the last {window.get('days')} complete billed days of the AVD "
        f"subscriptions whose cost history is within {avd_cost.LAG_TOLERANCE_DAYS} days of the newest; a subscription further behind "
        "is left out of the window and named in the limitations. Per month and per year are this window scaled to 365 days: "
        "a run rate, not a forecast.",
        "2. Host pools: each pool's session host VMs and their disks and NICs. A pool's hosts are the session host register, "
        "every host that sent an agent heartbeat in the window, and every VM billed in the pool's resource groups named like "
        "its hosts, so hosts that autoscale created and deleted between register snapshots are still counted; their disks "
        "and NICs are matched by name.",
        "3. Shared: everything else billed in the resource groups the hosts live in, by type. Profile storage is any storage "
        "account whose file shares are profile shares (fslogix, profile, remoteapp…), wherever it sits, attributed to pools "
        "by the avd-pool virtual tag, then by resource group, then by a share or account name carrying a pool's token, and "
        "split across those pools by users. An unattributed account is in the estate and in no pool.",
        "4. Right-sizing: premium file shares bill on provisioned capacity. Saving = provisioned less max(100 GiB, used × 1.3) "
        "at the account's own cost per provisioned GiB, capped at the premium list rate ($0.20/GiB/month).",
        "5. Excess host-hours: per pool-hour, hosts on (heartbeat with an available sample) beyond hosts needed, where needed is "
        "sessions ÷ max sessions per host rounded up (pooled) or hosts with a session (personal). Priced at the billed compute "
        "rate per host-hour: what deallocating would take off the bill. Disks bill whether a host runs or not and are not counted.",
        "6. Reductions are measured, not targets; AVD optimised = today less those. The planning figure adds "
        f"{summary.get('headroomPercent', 0):g}% headroom for growth, estimate error and hosts still being built.",
        "7. Demand: hourly maxima of active and disconnected sessions from the agent heartbeat, all pools at the same instant. "
        "Occupied = active + disconnected: a disconnected session holds its desktop until sign-out, so a product licensed per "
        "occupied desktop is sized on the larger figure.",
        "8. Not counted: Microsoft 365 and Windows licensing already held; ExpressRoute, VPN and on-premises network; endpoint "
        "hardware; managed service fees; backup vaults outside the AVD resource groups (they protect other estates too).",
    ]


def _scaled_row(sheet: Worksheet, row: int, label: str, value: Mapping[str, Any], money: str, *, bold: bool = False, fill: Any = None, note: str = "", negate: bool = False) -> int:
    sheet.cell(row=row, column=1, value=label).font = Font(bold=bold)
    for column, key in ((2, "window"), (3, "monthly"), (4, "annual")):
        amount = value.get(key)
        if isinstance(amount, (int, float)) and negate:
            amount = -amount
        cell = sheet.cell(row=row, column=column, value=amount)
        cell.number_format = money
        cell.font = Font(bold=bold)
    sheet.cell(row=row, column=5, value=note).font = _SUBTITLE_FONT
    if fill is not None:
        for column in range(1, 6):
            sheet.cell(row=row, column=column).fill = fill
    return row + 1


def _summary_sheet(sheet: Worksheet, estate: Mapping[str, Any], utilization: Mapping[str, Any]) -> None:
    summary = estate.get("summary") or {}
    money = _money_format(estate.get("currency"))
    row = _sheet_title(sheet, "Azure Virtual Desktop — what the estate costs", _subtitle(estate))
    sheet.page_setup.orientation = "landscape"

    sheet.cell(row=row, column=1, value="Headline").font = _SECTION_FONT
    row = _header_row(sheet, row + 1, ["Measure", "Window", "Per month", "Per year", "Note"])
    row = _scaled_row(sheet, row, "AVD today", summary.get("total") or {}, money, bold=True, fill=_SUBTLE_FILL,
                      note="Host pools plus everything billed in the AVD groups and profile storage anywhere")
    row = _scaled_row(sheet, row, "Host pools (session hosts, disks, NICs)", summary.get("pools") or {}, money,
                      note=f"{summary.get('hostsSeen', 0):,} hosts billed; {summary.get('hostsUnregistered', 0):,} not in the current register")
    row = _scaled_row(sheet, row, "Shared and profile storage", summary.get("shared") or {}, money,
                      note=f"{summary.get('profileAccounts', 0):,} profile storage accounts; {summary.get('resourceGroups', 0):,} resource groups")
    row = _scaled_row(sheet, row, "Reductions already measured", summary.get("reductions") or {}, money, negate=True,
                      note="Excess host-hours, premium shares right-sized, pools with no users")
    row = _scaled_row(sheet, row, "AVD optimised", summary.get("optimised") or {}, money, bold=True, fill=_SUBTLE_FILL,
                      note="Today less the reductions")
    row = _scaled_row(sheet, row, f"Planning figure (+{summary.get('headroomPercent', 0):g}% headroom)", summary.get("planning") or {}, money,
                      bold=True, fill=_UNDER_FILL, note="Use this for budgets and comparisons")
    for label, value, number_format in (
        ("Users connected in the window", summary.get("users"), _COUNT),
        ("Cost per user, per month", summary.get("costPerUserMonth"), money),
        ("Profile storage provisioned (GiB)", summary.get("profileProvisionedGib"), _COUNT),
        ("Profile storage used (GiB)", summary.get("profileUsedGib"), _COUNT),
    ):
        sheet.cell(row=row, column=1, value=label)
        cell = sheet.cell(row=row, column=2, value=value)
        if number_format and isinstance(value, (int, float)):
            cell.number_format = number_format
        row += 1
    row += 1

    sheet.cell(row=row, column=1, value="What AVD costs, by component").font = _SECTION_FONT
    row = _header_row(sheet, row + 1, ["Component", "Resources", "Window", "Per month", "Per year", "Note"])
    for item in estate.get("stack") or []:
        sheet.cell(row=row, column=1, value=item["label"])
        sheet.cell(row=row, column=2, value=item.get("resources")).number_format = _COUNT
        for column, key in ((3, "cost"), (4, "monthlyCost"), (5, "annualCost")):
            sheet.cell(row=row, column=column, value=item.get(key)).number_format = money
        cell = sheet.cell(row=row, column=6, value=item.get("note") or "")
        cell.font = _SUBTITLE_FONT
        cell.alignment = _WRAP
        row += 1
    total = summary.get("total") or {}
    sheet.cell(row=row, column=1, value="AVD today").font = _BOLD
    for column, key in ((3, "window"), (4, "monthly"), (5, "annual")):
        cell = sheet.cell(row=row, column=column, value=total.get(key))
        cell.number_format = money
        cell.font = _BOLD
    for column in range(1, 7):
        sheet.cell(row=row, column=column).fill = _SUBTLE_FILL
    row += 2

    sheet.cell(row=row, column=1, value="Reductions already measured").font = _SECTION_FONT
    row = _header_row(sheet, row + 1, ["Action", "Window", "Per month", "Per year", "Basis"])
    for item in estate.get("reductions") or []:
        row = _scaled_row(
            sheet, row, item["label"],
            {"window": item.get("cost"), "monthly": item.get("monthlyCost"), "annual": item.get("annualCost")},
            money, negate=True, note=item.get("basis") or "",
        )
        sheet.cell(row=row - 1, column=5).alignment = _WRAP
    row = _scaled_row(sheet, row, "AVD optimised", summary.get("optimised") or {}, money, bold=True, fill=_SUBTLE_FILL)
    row = _scaled_row(sheet, row, f"Planning figure (+{summary.get('headroomPercent', 0):g}%)", summary.get("planning") or {}, money, bold=True, fill=_UNDER_FILL)
    row += 1

    demand = (utilization.get("demand") or {}) if utilization.get("status") == "ok" else {}
    measures = demand.get("measures") or {}
    if measures:
        sheet.cell(row=row, column=1, value="Demand (concurrent sessions, hourly maxima)").font = _SECTION_FONT
        row = _header_row(sheet, row + 1, ["Measure", "Peak", "p99", "p95", "p90", "Median", "Mean"])
        for label, key in (("Active sessions", "active"), ("Disconnected sessions", "disconnected"), ("Occupied desktops (active + disconnected)", "total")):
            stats = measures.get(key) or {}
            sheet.cell(row=row, column=1, value=label).font = Font(bold=key == "total")
            for column, field in ((2, "peak"), (3, "p99"), (4, "p95"), (5, "p90"), (6, "median"), (7, "mean")):
                cell = sheet.cell(row=row, column=column, value=stats.get(field))
                cell.number_format = _DECIMAL if field == "mean" else _COUNT
            row += 1
        row += 1

    sheet.cell(row=row, column=1, value="Method and assumptions").font = _SECTION_FONT
    row += 1
    for note in _method_notes(estate):
        cell = sheet.cell(row=row, column=1, value=note)
        cell.alignment = _WRAP
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
        sheet.row_dimensions[row].height = 48
        row += 1
    row += 1
    sheet.cell(row=row, column=1, value="Data limitations").font = _SECTION_FONT
    row += 1
    for limitation in estate.get("limitations") or ["None recorded."]:
        cell = sheet.cell(row=row, column=1, value=f"• {limitation}")
        cell.alignment = _WRAP
        cell.fill = _INFO_FILL
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=8)
        sheet.row_dimensions[row].height = 32
        row += 1
    _autosize(sheet, {1: 60, 2: 15, 3: 15, 4: 15, 5: 15, 6: 40, 7: 12, 8: 12})
    sheet.freeze_panes = "A4"


def _pools_sheet(sheet: Worksheet, estate: Mapping[str, Any]) -> None:
    money = _money_format(estate.get("currency"))
    pools: Sequence[Mapping[str, Any]] = estate.get("hostPools") or []
    row = _sheet_title(
        sheet, "Cost by host pool",
        f"{len(pools)} host pools · {_subtitle(estate)} · direct cost is hosts, disks and NICs including hosts autoscale created and deleted; "
        "profile storage is attributed by tag, resource group or name and split by users",
    )
    sheet.page_setup.orientation = "landscape"
    columns: list[Column] = [
        ("Host pool", _field("name"), None, 30),
        ("Type", _field("hostPoolType"), None, 10),
        ("Scaling plan", lambda record: record.get("scalingPlan") or "none", None, 30),
        ("Hosts registered", _field("sessionHosts"), _COUNT, 11),
        ("Hosts billed", _field("hostsSeen"), _COUNT, 10),
        ("Not in register", _field("hostsUnregistered"), _COUNT, 11),
        ("Direct cost", _field("directCost"), money, 13),
        ("of which unregistered hosts", _field("unregisteredCost"), money, 14),
        ("Profile storage", _field("profileCost"), money, 13),
        ("Profile accounts", _field("profileAccounts"), None, 30),
        ("Total (window)", _field("totalCost"), money, 13),
        ("Per month", _field("monthlyCost"), money, 13),
        ("Per year", _field("annualCost"), money, 13),
        ("Users", _field("users"), _COUNT, 9),
        ("Session hours", _field("sessionHours"), _DECIMAL, 12),
        ("Per user, per month", _field("costPerUserMonth"), money, 13),
        ("Excess host-hours", _field("excessHostHours"), _COUNT, 12),
        ("Excess share", lambda record: _fraction(record.get("excessShare")), _PERCENT, 11),
        ("Excess billed compute", _field("excessBilledComputeCost"), money, 14),
        ("No users", _no_users, None, 12),
    ]
    first, last = _write_table(sheet, row, columns, pools)
    for offset, record in enumerate(pools):
        current = first + offset
        if record.get("idle"):
            sheet.cell(row=current, column=1).fill = _WARN_FILL
        if record.get("hostsUnregistered"):
            sheet.cell(row=current, column=6).fill = _INFO_FILL
    summary = estate.get("summary") or {}
    total_row = last + 1 if pools else first
    sheet.cell(row=total_row, column=1, value="All host pools").font = _BOLD
    sheet.cell(row=total_row, column=5, value=summary.get("hostsSeen")).number_format = _COUNT
    sheet.cell(row=total_row, column=6, value=summary.get("hostsUnregistered")).number_format = _COUNT
    pools_total = summary.get("pools") or {}
    for column, key in ((11, "window"), (12, "monthly"), (13, "annual")):
        cell = sheet.cell(row=total_row, column=column, value=pools_total.get(key))
        cell.number_format = money
        cell.font = _BOLD
    sheet.cell(row=total_row, column=14, value=summary.get("users")).number_format = _COUNT
    for column in range(1, len(columns) + 1):
        sheet.cell(row=total_row, column=column).fill = _SUBTLE_FILL
    sheet.freeze_panes = sheet.cell(row=first, column=2)


def _profile_sheet(sheet: Worksheet, estate: Mapping[str, Any]) -> None:
    money = _money_format(estate.get("currency"))
    accounts: Sequence[Mapping[str, Any]] = estate.get("profileStorage") or []
    summary = estate.get("summary") or {}
    row = _sheet_title(
        sheet, "Profile storage — provisioned against used",
        f"{len(accounts)} accounts · {summary.get('profileProvisionedGib') or 0:,.0f} GiB provisioned, {summary.get('profileUsedGib') or 0:,.0f} GiB used · "
        "premium shares bill on provisioned capacity; saving = right-size to used × 1.3 (floor 100 GiB) at the account's rate, capped at the premium list rate",
    )
    sheet.page_setup.orientation = "landscape"
    labels = {"resource-group": "resource group", "tag": "avd-pool tag", "name": "name", "unattributed": "not attributed"}
    columns: list[Column] = [
        ("Storage account", _field("name"), None, 26),
        ("Resource group", _field("resourceGroup"), None, 28),
        ("Region", _field("location"), None, 11),
        ("SKU", _field("sku"), None, 16),
        ("Shares", _field("shares"), None, 40),
        ("Provisioned GiB", _field("provisionedGib"), _COUNT, 13),
        ("Used GiB", _field("usedGib"), _COUNT, 11),
        ("Used %", lambda record: _fraction(record.get("usedPercent")), _PERCENT, 9),
        ("Cost (window)", _field("cost"), money, 13),
        ("Per month", _field("monthlyCost"), money, 12),
        ("Per year", _field("annualCost"), money, 12),
        ("Serves", lambda record: record.get("hostPools") or ["not attributed"], None, 40),
        ("Attributed by", lambda record: labels.get(str(record.get("attribution")), record.get("attribution")), None, 14),
        ("In AVD groups", lambda record: "yes" if record.get("inAvdGroups") else "no", None, 11),
        ("Saving if right-sized (window)", _field("rightsizeSaving"), money, 15),
        ("Saving per year", _field("rightsizeSavingAnnual"), money, 13),
    ]
    first, last = _write_table(sheet, row, columns, accounts)
    for offset, record in enumerate(accounts):
        if record.get("attribution") == "unattributed":
            sheet.cell(row=first + offset, column=12).fill = _WARN_FILL
    if accounts:
        sheet.conditional_formatting.add(
            f"H{first}:H{last}",
            ColorScaleRule(start_type="num", start_value=0, start_color="F8D7DA", mid_type="num", mid_value=0.5, mid_color="FDE9D9",
                           end_type="num", end_value=1, end_color="D6F0E0"),
        )
    sheet.freeze_panes = sheet.cell(row=first, column=2)


def _shared_sheet(sheet: Worksheet, estate: Mapping[str, Any]) -> None:
    money = _money_format(estate.get("currency"))
    shared: Sequence[Mapping[str, Any]] = estate.get("shared") or []
    labels = {item["key"]: item["label"] for item in estate.get("stack") or []}
    row = _sheet_title(
        sheet, "Shared resources in the AVD groups",
        f"{estate.get('sharedTotal', len(shared))} resources billed in the AVD resource groups that no host pool claims"
        + (f"; the {len(shared)} most expensive are listed" if estate.get("sharedTotal", 0) > len(shared) else ""),
    )
    columns: list[Column] = [
        ("Resource", _field("name"), None, 44),
        ("Type", lambda record: str(record.get("resourceType") or "").split("/")[-1], None, 20),
        ("Resource group", _field("resourceGroup"), None, 40),
        ("Component", lambda record: labels.get(str(record.get("bucket")), record.get("bucket")), None, 44),
        ("Cost (window)", _field("cost"), money, 13),
        ("Per month", _field("monthlyCost"), money, 12),
        ("Per year", _field("annualCost"), money, 12),
    ]
    first, _last = _write_table(sheet, row, columns, shared)
    sheet.freeze_panes = sheet.cell(row=first, column=1)


def _daily_sheet(sheet: Worksheet, cost: Mapping[str, Any]) -> None:
    money = _money_format(cost.get("currency"))
    keys: list[str] = list(cost.get("seriesKeys") or [])
    daily: Sequence[Mapping[str, Any]] = cost.get("daily") or []
    row = _sheet_title(sheet, "Daily host pool cost and usage", "Amortized cost per day by host pool (the largest pools named, the rest as Other), against session hours and users")
    headers = ["Date", *keys, "Total", "Session hours", "Users"]
    header_row = row
    first = _header_row(sheet, header_row, headers)
    current = first
    for point in daily:
        sheet.cell(row=current, column=1, value=str(point.get("date") or ""))
        for index, key in enumerate(keys, start=2):
            sheet.cell(row=current, column=index, value=point.get(key) or 0).number_format = money
        sheet.cell(row=current, column=len(keys) + 2, value=point.get("total")).number_format = money
        sheet.cell(row=current, column=len(keys) + 3, value=point.get("sessionHours")).number_format = _DECIMAL
        sheet.cell(row=current, column=len(keys) + 4, value=point.get("users")).number_format = _COUNT
        current += 1
    last = current - 1
    _autosize(sheet, {1: 12, **{index: 16 for index in range(2, len(headers) + 1)}})
    sheet.freeze_panes = sheet.cell(row=first, column=2)
    if last >= first and keys:
        chart = BarChart()
        chart.type = "col"
        chart.grouping = "stacked"
        chart.overlap = 100
        chart.title = "Daily cost by host pool"
        chart.height, chart.width = 9, 26
        chart.add_data(Reference(sheet, min_col=2, max_col=len(keys) + 1, min_row=header_row, max_row=last), titles_from_data=True)
        chart.set_categories(Reference(sheet, min_col=1, min_row=first, max_row=last))
        _show_axes(chart, "Day", "Amortized cost")
        chart.x_axis.txPr = _axis_label_text(rotation_degrees=-45)
        sheet.add_chart(chart, f"A{last + 3}")
        hours = LineChart()
        hours.title = "Session hours per day"
        hours.height, hours.width = 7, 26
        hours.add_data(Reference(sheet, min_col=len(keys) + 3, min_row=header_row, max_row=last), titles_from_data=True)
        hours.set_categories(Reference(sheet, min_col=1, min_row=first, max_row=last))
        _show_axes(hours, "Day", "Session hours")
        hours.x_axis.txPr = _axis_label_text(rotation_degrees=-45)
        sheet.add_chart(hours, f"A{last + 22}")


def _demand_sheet(sheet: Worksheet, utilization: Mapping[str, Any]) -> None:
    demand = (utilization.get("demand") or {}) if utilization.get("status") == "ok" else {}
    measures = demand.get("measures") or {}
    window_days = int((utilization.get("filters") or {}).get("days") or 0)
    window_hours = window_days * 24
    measured_hours = int(demand.get("hours", 0) or 0)
    coverage = f"{measured_hours:,} of {window_hours:,} hours measured" if window_hours else f"{measured_hours:,} hours measured"
    row = _sheet_title(
        sheet, "Demand and licence sizing",
        f"Hourly maxima, {coverage} on {demand.get('days', 0):,} days of a {window_days}-day window, all pools at the same instant · "
        "occupied = active + disconnected (a disconnected session holds its desktop until sign-out)",
    )
    if not measures:
        sheet.cell(row=row, column=1, value="No session host heartbeat in the window.").font = _SUBTITLE_FONT
        return
    sheet.cell(row=row, column=1, value="Concurrent sessions").font = _SECTION_FONT
    row = _header_row(sheet, row + 1, ["Measure", "Peak", "p99", "p95", "p90", "Median", "Mean"])
    for label, key in (("Active sessions", "active"), ("Disconnected sessions", "disconnected"), ("Occupied desktops", "total")):
        stats = measures.get(key) or {}
        sheet.cell(row=row, column=1, value=label).font = Font(bold=key == "total")
        for column, field in ((2, "peak"), (3, "p99"), (4, "p95"), (5, "p90"), (6, "median"), (7, "mean")):
            sheet.cell(row=row, column=column, value=stats.get(field)).number_format = _DECIMAL if field == "mean" else _COUNT
        if key == "total":
            for column in range(1, 8):
                sheet.cell(row=row, column=column).fill = _SUBTLE_FILL
        row += 1
    peaks = demand.get("dailyPeaks") or {}
    row += 1
    sheet.cell(row=row, column=1, value="Daily peak of active sessions").font = _SECTION_FONT
    row = _header_row(sheet, row + 1, ["Days", "Median", "Max"])
    for label, median, maximum in (("Weekdays", peaks.get("weekdayMedian"), peaks.get("weekdayMax")), ("Weekends", peaks.get("weekendMedian"), peaks.get("weekendMax"))):
        sheet.cell(row=row, column=1, value=label)
        sheet.cell(row=row, column=2, value=median).number_format = _COUNT
        sheet.cell(row=row, column=3, value=maximum).number_format = _COUNT
        row += 1
    row += 1
    sheet.cell(row=row, column=1, value="Licence sizing: hours per 30 days a cap would have been exceeded (figures are scaled to 30 days, so they can be fractional)").font = _SECTION_FONT
    row = _header_row(sheet, row + 1, ["Licences", "What this count is", "Hours over cap (active), per 30 days", "Days affected (active), per 30 days", "Hours over cap (occupied), per 30 days"])
    for item in demand.get("licenceCurve") or []:
        sheet.cell(row=row, column=1, value=item.get("licences")).number_format = _COUNT
        sheet.cell(row=row, column=2, value=item.get("label") or "")
        sheet.cell(row=row, column=3, value=item.get("hoursOverActive")).number_format = _DECIMAL
        sheet.cell(row=row, column=4, value=item.get("daysOverActive")).number_format = _DECIMAL
        sheet.cell(row=row, column=5, value=item.get("hoursOverTotal")).number_format = _DECIMAL
        if item.get("label"):
            for column in range(1, 6):
                sheet.cell(row=row, column=column).fill = _SUBTLE_FILL
        row += 1
    row += 1
    sheet.cell(row=row, column=1, value="Capacity by host pool").font = _SECTION_FONT
    columns: list[Column] = [
        ("Host pool", _field("name"), None, 32),
        ("Type", _field("hostPoolType"), None, 10),
        ("Max sessions per host", _field("maxSessionLimit"), _COUNT, 12),
        ("Peak sessions", _field("peakSessions"), _COUNT, 11),
        ("Average sessions", _field("averageSessions"), _DECIMAL, 12),
        ("Hosts at peak", _field("hostsAtPeak"), _COUNT, 11),
        ("Peak occupancy", lambda record: _fraction(record.get("peakOccupancyPercent")), _PERCENT, 12),
        ("Idle pool-hours", _field("idleHostHours"), _COUNT, 12),
        ("Pool-hours with a host available", _field("hostHours"), _COUNT, 14),
        ("Idle share", lambda record: _fraction(record.get("idleHourShare")), _PERCENT, 10),
    ]
    _write_table(sheet, row + 1, columns, utilization.get("hostPools") or [])
    _autosize(sheet, {1: 32, 2: 18, 3: 20, 4: 20, 5: 20})


def _users_sheet(sheet: Worksheet, cost: Mapping[str, Any]) -> None:
    money = _money_format(cost.get("currency"))
    users: Sequence[Mapping[str, Any]] = cost.get("users") or []
    row = _sheet_title(
        sheet, "Cost per user (showback)",
        f"Each pool's cost over the days with connection history, split by the user's share of its session hours · the {len(users)} highest",
    )
    columns: list[Column] = [
        ("User", _field("user"), None, 40),
        ("Allocated cost (window)", _field("allocatedCost"), money, 16),
        ("Session hours", _field("sessionHours"), _DECIMAL, 12),
        ("Connections", _field("connections"), _COUNT, 11),
        ("Host pools", _field("hostPools"), None, 50),
    ]
    first, _last = _write_table(sheet, row, columns, users)
    sheet.freeze_panes = sheet.cell(row=first, column=2)


def _hosts_sheet(sheet: Worksheet, hosts_payload: Mapping[str, Any]) -> None:
    hosts: Sequence[Mapping[str, Any]] = (hosts_payload.get("hosts") or []) if hosts_payload.get("status") == "ok" else []
    summary = hosts_payload.get("summary") or {}
    row = _sheet_title(
        sheet, "Session hosts",
        f"{len(hosts)} hosts in the current register · {summary.get('available', 0)} available, {summary.get('shutdown', 0)} shut down, "
        f"{summary.get('unavailable', 0)} unavailable · latest agent {summary.get('latestAgentVersion') or '–'}, {summary.get('behindLatestAgent', 0)} behind",
    )

    def perf(key: str) -> Getter:
        return lambda record: (record.get("perfCounters") or {}).get(key)

    def telemetry(kind: str, key: str) -> Getter:
        return lambda record: ((record.get("vmTelemetry") or {}).get(kind) or {}).get(key)

    columns: list[Column] = [
        ("Session host", _field("name"), None, 28),
        ("Host pool", _field("hostPool"), None, 28),
        ("Status", _field("status"), None, 12),
        ("Power", _field("powerState"), None, 12),
        ("Sessions", _field("sessions"), _COUNT, 9),
        ("Max per host", _field("maxSessionLimit"), _COUNT, 10),
        ("VM size", _field("vmSize"), None, 18),
        ("Agent", _field("agentVersion"), None, 16),
        ("OS", _field("osVersion"), None, 20),
        ("Last heartbeat", _field("lastHeartBeat"), None, 20),
        ("Hours reporting", _field("hoursReporting"), _COUNT, 11),
        ("Availability", lambda record: _fraction(record.get("availabilityPercent")), _PERCENT, 11),
        ("Peak sessions", _field("peakSessions"), _COUNT, 11),
        ("Average sessions", _field("averageSessions"), _DECIMAL, 12),
        ("Users", _field("users"), _COUNT, 9),
        ("Connections", _field("connections"), _COUNT, 11),
        ("Failed connections", _field("failedConnections"), _COUNT, 12),
        ("CPU p95 (agent)", perf("cpuP95"), _DECIMAL, 12),
        ("CPU p95 (VM)", telemetry("cpu", "p95"), _DECIMAL, 12),
        ("Memory p95 (VM)", telemetry("memory", "p95"), _DECIMAL, 12),
        ("Failed health checks", lambda record: record.get("failedHealthChecks") or [], None, 40),
    ]
    first, _last = _write_table(sheet, row, columns, hosts)
    for offset, record in enumerate(hosts):
        if record.get("failedHealthChecks"):
            sheet.cell(row=first + offset, column=3).fill = _WARN_FILL
    sheet.freeze_panes = sheet.cell(row=first, column=2)


def build_avd_workbook(database: Any, filters: report.AvdFilters, *, headroom_percent: float = avd_estate.DEFAULT_HEADROOM_PERCENT) -> bytes | None:
    """The workbook, or None when the estate has not been collected yet."""
    cost_detail = avd_cost.build_cost_detail(database, filters)
    estate = avd_estate.build_estate(database, filters, headroom_percent, cost_detail=cost_detail)
    if estate.get("status") != "ok":
        return None
    cost = cost_detail[0]
    utilization = report.build_utilization(database, filters)
    hosts = report.build_session_hosts(database, filters)

    workbook = Workbook()
    summary = workbook.active
    summary.title = SHEETS[0]
    _summary_sheet(summary, estate, utilization)
    _pools_sheet(workbook.create_sheet(SHEETS[1]), estate)
    _profile_sheet(workbook.create_sheet(SHEETS[2]), estate)
    _shared_sheet(workbook.create_sheet(SHEETS[3]), estate)
    _daily_sheet(workbook.create_sheet(SHEETS[4]), cost)
    _demand_sheet(workbook.create_sheet(SHEETS[5]), utilization)
    _users_sheet(workbook.create_sheet(SHEETS[6]), cost)
    _hosts_sheet(workbook.create_sheet(SHEETS[7]), hosts)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
