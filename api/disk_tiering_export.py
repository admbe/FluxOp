"""Disk tiering workbook: GET /api/reports/disk-tiering/export.

The native Flux counterpart of the offline Premium SSD to Standard SSD
workbook: a "Savings Summary" sheet (headline, status x disk group matrix,
thresholds, method) and a "Disk Analysis" sheet with one row per disk and the
workbook's columns. The layout is the executive (financial planner)
workbook's, from api/executive_export.py: title rows, header band, fonts,
fills and number formats. Every figure comes from the Disk tiering report the
page shows; the workbook writes values, not formulas, and calculates nothing
the report does not.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timezone
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from openpyxl.formatting.rule import ColorScaleRule
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from .disk_tiering import (
    ASR_REPLICA,
    GROUPS,
    KEEP_VALIDATE,
    LATENCY_REVIEW,
    STRONG_CANDIDATE,
    standard_ssd_base_limits,
)

# The executive workbook's house style, shared so the reports read as one set.
from .executive_export import (
    _INFO_FILL,
    _OVER_FILL,
    _PERCENT,
    _SECTION_FONT,
    _SUBTITLE_FONT,
    _SUBTLE_FILL,
    _UNDER_FILL,
    _WARN_FILL,
    _autosize,
    _header_row,
    _sheet_title,
)

SHEETS: tuple[str, ...] = ("Savings Summary", "Disk Analysis")
_DECIMAL = "#,##0.00"
_COUNT = "#,##0"
_DATE = "yyyy-mm-dd"
_WRAP = Alignment(wrap_text=True, vertical="top")
_BOLD = Font(bold=True)

HEADLINE: tuple[tuple[str, str], ...] = (
    ("Switch now: Strong Candidate, attached disks", "switchNowAttached"),
    ("Switch now: Strong Candidate, disks on deallocated VMs", "switchNowDeallocated"),
    ("Subtotal - switch now", "switchNow"),
    ("Next: Review band, attached disks", "reviewAttached"),
    ("DR decision: ASR replica disks (set via ASR replication settings, not on the disk)", "asrDecision"),
    ("Unattached, non-ASR disks (switch value; deleting saves the full Premium price instead)", "unattached"),
    ("Everything that fits Standard SSD limits and nets a saving", "potential"),
)


def workbook_filename(generated: date) -> str:
    return f"flux-disk-tiering-{generated:%Y-%m-%d}.xlsx"


def _money_format(currency: str) -> str:
    code = (currency or "USD").upper()
    return "$#,##0" if code == "USD" else f'#,##0 "{code}"'


def _text(value: Any) -> Any:
    # openpyxl stores a string starting with "=" as a formula.
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@")):
        return f"'{value}"
    return value


def _date(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _window_text(report: Mapping[str, Any]) -> str:
    run = report.get("run") or {}
    start = _date(run.get("windowStart"))
    end = _date(run.get("windowEnd"))
    if not start or not end:
        return "no assessment window yet"
    return f"{start:%Y-%m-%d} to {end:%Y-%m-%d} UTC ({run.get('windowDays')} days)"


def _method_notes(report: Mapping[str, Any]) -> list[str]:
    thresholds = report.get("thresholds") or {}
    hours = thresholds.get("hoursPerMonth") or 730
    e50 = standard_ssd_base_limits(50)
    e60 = standard_ssd_base_limits(60)
    e70 = standard_ssd_base_limits(70)
    e80 = standard_ssd_base_limits(80)
    return [
        "1. Source: Azure Monitor platform metrics via metrics:getBatch (no agent), "
        f"{_window_text(report)}, 5-minute grain, collected by the flux-disk-tiering job "
        "into hourly rollups; Azure Resource Graph for the disk inventory, provisioned "
        "IOPS/MB/s and VM/LUN mapping; the Flux price sheet (Consumption) for prices.",
        "2. Avg columns: mean of 5-minute averages. P95 columns: 95th percentile of hourly "
        "peaks, where each hourly peak is the busiest 5-minute average in that hour. Max: "
        "busiest 5-minute average in the window. Azure reports the same value for "
        "\"maximum\" and \"average\" on composite disk metrics, so hourly data carries no peak. "
        "Throughput is MiB/s.",
        "3. Latency: Azure publishes one combined read+write latency per LUN, so the same "
        "value fills both latency columns. Latency and queue depth are the 95th percentile "
        "of hourly averages; spike percentiles (of hourly peaks) are in Source Export / "
        "Notes. No latency or queue exists for disks without a running VM, and the status "
        "then treats the guardrail as passed.",
        "4. SKU Max IOPS / MB/s: provisioned values from Resource Graph, which reflect any "
        "performance-tier override.",
        "5. Proposed tier: the same-size Standard SSD tier, proposed only when P95 total IOPS "
        f"and MB/s fit that tier's base limits (E1-E50 {e50[0]:,} IOPS / {e50[1]:,} MB/s; "
        f"E60 {e60[0]:,} / {e60[1]:,}; E70 {e70[0]:,} / {e70[1]:,}; E80 {e80[0]:,} / "
        f"{e80[1]:,}; bursting ignored).",
        "6. Monthly Savings = Premium tier list price - Standard SSD tier list price - "
        f"estimated transactions (average read+write IOPS x {hours:g} h x 3,600 s x regional "
        "price per 100M operations). Transactions are not capped here, so the estimate is a "
        "floor for busy disks. Blank Monthly Savings means keep Premium or no price.",
        "7. Changing tier needs the VM deallocated (a short outage), cannot run while a SAS "
        "export is active, and moves a single-instance VM SLA from 99.9% to 99.5%. The ASR "
        "replica tier decides the VM's performance after failover.",
        "8. Owner Validation is left blank for owners. Decision / Rationale holds a "
        "machine-drafted proposal, not a decision.",
    ]


def _summary_sheet(sheet: Worksheet, report: Mapping[str, Any]) -> None:
    summary = report.get("summary") or {}
    headline = summary.get("headline") or {}
    currency = report.get("currency") or "USD"
    money = _money_format(currency)
    subtitle = (
        f"Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC} · window "
        f"{_window_text(report)} · currency {currency} · produced by FluxFinOps governed reporting"
    )
    if report.get("overridden"):
        subtitle += " · what-if thresholds, not the job's"
    row = _sheet_title(sheet, "Premium SSD to Standard SSD — savings summary", subtitle)
    sheet.page_setup.orientation = "landscape"

    sheet.cell(row=row, column=1, value="Headline").font = _SECTION_FONT
    row = _header_row(sheet, row + 1, ["Measure", "Disks", "Annual net saving", "Monthly net saving"])
    for label, key in HEADLINE:
        entry = headline.get(key) or {}
        emphasised = key in {"switchNow", "potential"}
        sheet.cell(row=row, column=1, value=label).font = Font(bold=emphasised)
        sheet.cell(row=row, column=2, value=entry.get("disks", 0)).number_format = _COUNT
        for column, field in ((3, "annualSavings"), (4, "monthlySavings")):
            cell = sheet.cell(row=row, column=column, value=entry.get(field, 0))
            cell.number_format = money
            cell.font = Font(bold=emphasised)
        if emphasised:
            for column in range(1, 5):
                sheet.cell(row=row, column=column).fill = _SUBTLE_FILL
        row += 1
    row += 1

    sheet.cell(
        row=row, column=1, value="Annual net savings by assessment status and disk group"
    ).font = _SECTION_FONT
    headers = ["Assessment status"]
    for group in GROUPS:
        headers.extend([f"{group} - disks", f"{group} - annual"])
    headers.extend(["All groups - disks", "All groups - annual"])
    row = _header_row(sheet, row + 1, headers)
    for item in summary.get("matrix") or []:
        sheet.cell(row=row, column=1, value=item["status"])
        column = 2
        for group in GROUPS:
            cell = item["groups"][group]
            sheet.cell(row=row, column=column, value=cell["disks"]).number_format = _COUNT
            sheet.cell(row=row, column=column + 1, value=cell["annualSavings"]).number_format = money
            column += 2
        sheet.cell(row=row, column=column, value=item["total"]["disks"]).number_format = _COUNT
        sheet.cell(row=row, column=column + 1, value=item["total"]["annualSavings"]).number_format = money
        row += 1
    group_totals = summary.get("groupTotals") or {}
    total = summary.get("total") or {}
    sheet.cell(row=row, column=1, value="Total").font = _BOLD
    column = 2
    for group in GROUPS:
        entry = group_totals.get(group) or {}
        for offset, field, fmt in ((0, "disks", _COUNT), (1, "annualSavings", money)):
            cell = sheet.cell(row=row, column=column + offset, value=entry.get(field, 0))
            cell.number_format = fmt
            cell.font = _BOLD
        column += 2
    for offset, field, fmt in ((0, "disks", _COUNT), (1, "annualSavings", money)):
        cell = sheet.cell(row=row, column=column + offset, value=total.get(field, 0))
        cell.number_format = fmt
        cell.font = _BOLD
    for index in range(1, len(headers) + 1):
        sheet.cell(row=row, column=index).fill = _SUBTLE_FILL
    row += 2

    thresholds = report.get("thresholds") or {}
    sheet.cell(row=row, column=1, value="Thresholds (Inputs)").font = _SECTION_FONT
    row = _header_row(sheet, row + 1, ["Input", "Value", "Unit", "Purpose"])
    inputs = (
        ("Strong candidate max utilisation", thresholds.get("strongMaxUtilization"), _PERCENT, "Percent",
         "Maximum of P95 IOPS and throughput utilisation"),
        ("Review max utilisation", thresholds.get("reviewMaxUtilization"), _PERCENT, "Percent",
         "Upper review band before the default keep / validate"),
        ("Latency review threshold", thresholds.get("latencyReviewMs"), _DECIMAL, "ms",
         "Flags P95 LUN latency for review"),
        ("Queue depth review threshold", thresholds.get("queueReviewDepth"), _DECIMAL, "count",
         "Flags sustained queue depth"),
        ("Assessment window", thresholds.get("windowDays"), _COUNT, "days",
         "Hourly rollups the statistics read"),
        ("Hours per month", thresholds.get("hoursPerMonth"), _COUNT, "hours",
         "Transaction estimate basis"),
    )
    for label, value, fmt, unit, purpose in inputs:
        sheet.cell(row=row, column=1, value=label)
        sheet.cell(row=row, column=2, value=value).number_format = fmt
        sheet.cell(row=row, column=3, value=unit)
        sheet.cell(row=row, column=4, value=purpose).font = _SUBTITLE_FONT
        row += 1
    row += 1

    sheet.cell(row=row, column=1, value="Method and assumptions").font = _SECTION_FONT
    row += 1
    for note in _method_notes(report):
        cell = sheet.cell(row=row, column=1, value=note)
        cell.alignment = _WRAP
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=11)
        sheet.row_dimensions[row].height = 45
        row += 1
    row += 1
    sheet.cell(row=row, column=1, value="Data limitations").font = _SECTION_FONT
    row += 1
    for limitation in report.get("limitations") or ["None recorded."]:
        cell = sheet.cell(row=row, column=1, value=f"• {limitation}")
        cell.alignment = _WRAP
        cell.fill = _INFO_FILL
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=11)
        sheet.row_dimensions[row].height = 30
        row += 1
    _autosize(sheet, {1: 58, **{index: 15 for index in range(2, 12)}})
    sheet.freeze_panes = "A4"


Getter = Callable[[Mapping[str, Any]], Any]


def _instance(record: Mapping[str, Any]) -> str:
    name = str(record.get("diskName") or "")
    lun = record.get("lun")
    if lun == "os":
        return f"{name} (OS disk)"
    if lun is not None and lun != "":
        return f"{name} (LUN {lun})"
    return name


def _columns(money: str) -> list[tuple[str, Getter, str | None, int]]:
    def field(key: str) -> Getter:
        return lambda record: record.get(key)

    return [
        ("Server", lambda record: record.get("vmName") or "", None, 22),
        ("Disk Instance", _instance, None, 44),
        ("Scope", field("group"), None, 24),
        ("Assessment Start", lambda record: _date(record.get("windowStart")), _DATE, 14),
        ("Assessment End", lambda record: _date(record.get("windowEnd")), _DATE, 14),
        ("Samples", field("hours"), _COUNT, 10),
        ("Current Azure Disk SKU", field("currentSku"), None, 22),
        ("Current Disk Size (GiB)", field("sizeGib"), _COUNT, 14),
        ("SKU Max IOPS", field("provisionedIops"), _COUNT, 13),
        ("SKU Max Throughput (MB/s)", field("provisionedMbps"), _COUNT, 14),
        ("Avg Read IOPS", field("readIopsAvg"), _DECIMAL, 12),
        ("Avg Write IOPS", field("writeIopsAvg"), _DECIMAL, 12),
        ("P95 Read IOPS", field("readIopsP95"), _DECIMAL, 12),
        ("P95 Write IOPS", field("writeIopsP95"), _DECIMAL, 12),
        ("Max Read IOPS", field("readIopsMax"), _DECIMAL, 12),
        ("Max Write IOPS", field("writeIopsMax"), _DECIMAL, 12),
        ("Avg Read MB/s", field("readMbpsAvg"), _DECIMAL, 12),
        ("Avg Write MB/s", field("writeMbpsAvg"), _DECIMAL, 12),
        ("P95 Read MB/s", field("readMbpsP95"), _DECIMAL, 12),
        ("P95 Write MB/s", field("writeMbpsP95"), _DECIMAL, 12),
        ("Max Read MB/s", field("readMbpsMax"), _DECIMAL, 12),
        ("Max Write MB/s", field("writeMbpsMax"), _DECIMAL, 12),
        ("P95 Read Latency (ms)", field("latencyP95"), _DECIMAL, 13),
        ("P95 Write Latency (ms)", field("latencyP95"), _DECIMAL, 13),
        ("P95 Queue Depth", field("queueP95"), _DECIMAL, 12),
        ("P95 Total IOPS", field("p95TotalIops"), _DECIMAL, 12),
        ("P95 Total Throughput (MB/s)", field("p95TotalMbps"), _DECIMAL, 14),
        ("IOPS Utilization", field("iopsUtilization"), _PERCENT, 12),
        ("Throughput Utilization", field("throughputUtilization"), _PERCENT, 13),
        ("Headroom", field("headroom"), _PERCENT, 11),
        ("Assessment Status", field("status"), None, 22),
        ("Proposed SKU / Tier", field("proposedTier"), None, 22),
        ("Monthly Savings", field("monthlySavings"), money, 14),
        ("Annual Savings", field("annualSavings"), money, 14),
        ("Owner Validation", lambda record: None, None, 16),
        ("Decision / Rationale", field("rationale"), None, 60),
        ("Source Export / Notes", field("notes"), None, 70),
    ]


_STATUS_FILLS = {
    STRONG_CANDIDATE: _UNDER_FILL,
    LATENCY_REVIEW: _WARN_FILL,
    KEEP_VALIDATE: _OVER_FILL,
}


def _analysis_sheet(sheet: Worksheet, report: Mapping[str, Any]) -> None:
    items: Sequence[Mapping[str, Any]] = report.get("items") or []
    money = _money_format(report.get("currency") or "USD")
    row = _sheet_title(
        sheet,
        "Disk analysis — Premium SSD tier-down",
        f"{len(items):,} Premium SSD disks · window {_window_text(report)} · sorted by monthly "
        "net saving. Decision / Rationale is a machine draft for owner validation.",
    )
    sheet.page_setup.orientation = "landscape"
    columns = _columns(money)
    header_row = row
    first = _header_row(sheet, header_row, [column[0] for column in columns])
    for index in range(1, len(columns) + 1):
        sheet.cell(row=header_row, column=index).alignment = Alignment(
            wrap_text=True, vertical="center"
        )
    sheet.row_dimensions[header_row].height = 34
    status_column = next(index for index, column in enumerate(columns, start=1) if column[0] == "Assessment Status")
    wrap_columns = {"Decision / Rationale", "Source Export / Notes"}
    current = first
    for record in items:
        for index, (header, getter, number_format, _) in enumerate(columns, start=1):
            value = getter(record)
            cell = sheet.cell(row=current, column=index, value=_text(value))
            if number_format and value is not None:
                cell.number_format = number_format
            if header in wrap_columns:
                cell.alignment = _WRAP
        fill = _STATUS_FILLS.get(str(record.get("status")))
        if fill is not None:
            sheet.cell(row=current, column=status_column).fill = fill
        if record.get("group") == ASR_REPLICA:
            sheet.cell(row=current, column=3).fill = _INFO_FILL
        current += 1
    last = max(first, current - 1)
    last_letter = get_column_letter(len(columns))
    sheet.auto_filter.ref = f"A{header_row}:{last_letter}{last}"
    sheet.freeze_panes = sheet.cell(row=first, column=3)
    thresholds = report.get("thresholds") or {}
    review = float(thresholds.get("reviewMaxUtilization") or 0.25)
    for header in ("IOPS Utilization", "Throughput Utilization"):
        index = next(position for position, column in enumerate(columns, start=1) if column[0] == header)
        letter = get_column_letter(index)
        if current > first:
            sheet.conditional_formatting.add(
                f"{letter}{first}:{letter}{last}",
                ColorScaleRule(
                    start_type="num", start_value=0, start_color="D6F0E0",
                    mid_type="num", mid_value=review, mid_color="FDE9D9",
                    end_type="num", end_value=1, end_color="F8D7DA",
                ),
            )
    _autosize(sheet, {index: column[3] for index, column in enumerate(columns, start=1)})


def build_disk_tiering_workbook(report: Mapping[str, Any]) -> bytes:
    workbook = Workbook()
    summary = workbook.active
    summary.title = SHEETS[0]
    _summary_sheet(summary, report)
    _analysis_sheet(workbook.create_sheet(SHEETS[1]), report)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
