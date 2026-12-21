"""Disk tiering workbook and endpoints. All disks and prices are synthetic."""

import unittest
from datetime import date, datetime, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from api import disk_tiering_store as store
from api.auth import require_reader
from api.database import FluxDatabase
from api.disk_tiering import DiskPriceBook, Thresholds, build_record, evaluate, sort_records, summarize
from api.disk_tiering_api import build_router
from api.disk_tiering_export import SHEETS, build_disk_tiering_workbook

SUB = "00000000-0000-4000-8000-000000000002"
PRICES = [
    {"meter_name": f"{letter}{tier} LRS Disk", "product": f"{family} SSD Managed Disks - {letter}{tier} LRS - US West 3",
     "unit_of_measure": "1/Month", "price_type": "Consumption", "unit_price": price, "currency": "USD",
     "effective_date": "2026-01-01"}
    for tier, prices in ((10, (30.0, 12.0)), (30, (150.0, 70.0)))
    for (family, letter), price in zip((("Premium", "P"), ("Standard", "E")), prices)
] + [{"meter_name": "Disk Operations", "product": "Standard SSD Managed Disks - LRS - US West 3",
      "unit_of_measure": "10K", "price_type": "Consumption", "unit_price": 0.002, "currency": "USD",
      "effective_date": "2026-01-01"}]


def records():
    book = DiskPriceBook(PRICES, today=date(2026, 9, 1))
    specs = [
        ("=quiet-data", 128, "Attached", {"hours": 720, "latencyHours": 720, "readIopsP95": 10.0, "writeIopsP95": 2.0,
                                          "readMbpsP95": 0.5, "writeMbpsP95": 0.2, "readIopsAvg": 1.0, "writeIopsAvg": 0.5,
                                          "latencyP95": 2.0, "latencySpikeP95": 6.0, "queueP95": 0.01, "queueSpikeP95": 0.1}),
        ("busy-data", 1024, "Attached", {"hours": 720, "readIopsP95": 900.0, "writeIopsP95": 50.0}),
        ("replica-data-ASRReplica", 128, "Unattached", None),
    ]
    output = []
    for index, (name, size, state, stats) in enumerate(specs):
        disk = {
            "diskId": f"/subscriptions/{SUB}/resourcegroups/rg/providers/microsoft.compute/disks/{name}",
            "name": name, "subscriptionId": SUB, "subscriptionName": "Synthetic", "resourceGroup": "rg",
            "region": "westus3", "skuName": "Premium_LRS", "sizeGib": size, "tier": "",
            "provisionedIops": 500 if size == 128 else 5000, "provisionedMbps": 100 if size == 128 else 200,
            "diskState": state, "vmName": "synthetic-vm" if state == "Attached" else "",
            "lun": str(index) if state == "Attached" else None,
        }
        output.append(evaluate(build_record(
            disk, stats, book, window_start="2026-08-13T00:00:00+00:00", window_end="2026-09-12T00:00:00+00:00",
            window_days=30, hours_per_month=730.0,
        ), Thresholds()))
    return output


def report(items):
    return {
        "status": "ok",
        "run": {"windowStart": "2026-08-13T00:00:00+00:00", "windowEnd": "2026-09-12T00:00:00+00:00", "windowDays": 30},
        "thresholds": Thresholds().as_dict(),
        "defaults": Thresholds().as_dict(),
        "overridden": False,
        "currency": "USD",
        "items": sort_records(items),
        "summary": summarize(items),
        "limitations": ["Synthetic limitation."],
    }


class WorkbookTests(unittest.TestCase):
    def setUp(self):
        self.items = records()
        self.report = report(self.items)
        self.book = load_workbook(BytesIO(build_disk_tiering_workbook(self.report)))

    def test_sheets(self):
        self.assertEqual(self.book.sheetnames, list(SHEETS))
        self.assertEqual(SHEETS, ("Savings Summary", "Disk Analysis"))

    def test_savings_summary_headline_matrix_and_inputs(self):
        sheet = self.book["Savings Summary"]
        rows = {row[0].value: row for row in sheet.iter_rows() if row[0].value}
        headline = self.report["summary"]["headline"]
        self.assertEqual(rows["Subtotal - switch now"][2].value, headline["switchNow"]["annualSavings"])
        self.assertEqual(
            rows["DR decision: ASR replica disks (set via ASR replication settings, not on the disk)"][2].value,
            headline["asrDecision"]["annualSavings"],
        )
        self.assertEqual(rows["Assessment status"][1].value, "Attached - disks")
        self.assertEqual(rows["Total"][9].value, 3)
        self.assertEqual(rows["Strong candidate max utilisation"][1].value, 0.1)
        self.assertEqual(rows["Strong candidate max utilisation"][1].number_format, "0.0%")
        text = " ".join(str(cell.value) for row in sheet.iter_rows() for cell in row if cell.value)
        self.assertIn("95th percentile of hourly peaks", text)
        self.assertIn("Synthetic limitation.", text)

    def test_disk_analysis_columns_rows_and_formats(self):
        sheet = self.book["Disk Analysis"]
        header = [cell.value for cell in sheet[5]]
        self.assertEqual(len(header), 37)
        self.assertEqual(header[:3], ["Server", "Disk Instance", "Scope"])
        self.assertEqual(header[-3:], ["Owner Validation", "Decision / Rationale", "Source Export / Notes"])
        column = {name: index for index, name in enumerate(header)}
        rows = list(sheet.iter_rows(min_row=6, values_only=True))
        self.assertEqual(len(rows), 3)
        monthly = [row[column["Monthly Savings"]] for row in rows]
        self.assertEqual(monthly[0], max(value for value in monthly if value is not None))
        first = rows[0]
        self.assertEqual(first[column["P95 Read Latency (ms)"]], first[column["P95 Write Latency (ms)"]])
        self.assertIsInstance(first[column["Assessment Start"]], datetime)
        self.assertEqual(sheet.auto_filter.ref, "A5:AK8")
        names = [row[column["Disk Instance"]] for row in rows]
        self.assertIn("'=quiet-data (LUN 0)", names)
        quiet_row = 6 + names.index("'=quiet-data (LUN 0)")
        self.assertEqual(sheet.cell(row=quiet_row, column=column["IOPS Utilization"] + 1).number_format, "0.0%")
        self.assertEqual(sheet.cell(row=quiet_row, column=column["Assessment Status"] + 1).value, "Strong Candidate")
        self.assertTrue(all(sheet.cell(row=r, column=column["Disk Instance"] + 1).data_type == "s" for r in range(6, 9)))


class EndpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "flux.duckdb")
        self.database.init()
        app = FastAPI()
        app.include_router(build_router(self.database))
        app.dependency_overrides[require_reader] = lambda: {"authenticated": True}
        self.client = TestClient(app)

    def tearDown(self):
        self.temp.cleanup()

    def test_not_collected_then_report_and_export(self):
        empty = self.client.get("/api/reports/disk-tiering")
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json()["status"], "not_collected")

        items = records()
        store.store_assessment_run(self.database, run={
            "runId": "synthetic-run", "computedAt": datetime(2026, 9, 12, tzinfo=timezone.utc),
            "status": "succeeded", "windowStart": datetime(2026, 8, 13, tzinfo=timezone.utc),
            "windowEnd": datetime(2026, 9, 12, tzinfo=timezone.utc), "windowDays": 30,
            "diskCount": len(items), "pricedCount": len(items), "currency": "USD",
            "thresholds": Thresholds().as_dict(), "collection": {"pendingDisks": 0}, "message": "synthetic",
        }, records=items)
        response = self.client.get("/api/reports/disk-tiering")
        body = response.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(len(body["items"]), 3)
        self.assertEqual(body["run"]["runId"], "synthetic-run")

        what_if = self.client.get("/api/reports/disk-tiering", params={"strongMax": 0.0, "reviewMax": 0.0})
        self.assertTrue(what_if.json()["overridden"])
        invalid = self.client.get("/api/reports/disk-tiering", params={"strongMax": 0.3, "reviewMax": 0.2})
        self.assertEqual(invalid.status_code, 422)

        export = self.client.get("/api/reports/disk-tiering/export")
        self.assertEqual(export.status_code, 200)
        self.assertIn("spreadsheetml", export.headers["content-type"])
        self.assertIn("flux-disk-tiering-", export.headers["content-disposition"])
        self.assertEqual(load_workbook(BytesIO(export.content)).sheetnames, list(SHEETS))

    def test_routes_are_registered_ahead_of_the_spa_fallback(self):
        from api.main import app

        paths = [getattr(route, "path", "") for route in app.routes]
        self.assertIn("/api/reports/disk-tiering", paths)
        self.assertIn("/api/reports/disk-tiering/export", paths)
        if "/{path:path}" in paths:
            self.assertLess(paths.index("/api/reports/disk-tiering"), paths.index("/{path:path}"))


if __name__ == "__main__":
    unittest.main()
