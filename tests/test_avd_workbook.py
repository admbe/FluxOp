"""The Virtual Desktop estate workbook, built over the synthetic estate from
tests/test_avd_estate.py: every sheet present, figures equal to the page's."""

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import load_workbook

from api.avd_report import AvdFilters
from api.avd_workbook import SHEETS, build_avd_workbook, workbook_filename
from api.database import FluxDatabase
from tests.test_avd_estate import DAYS, NOW, seed


class WorkbookTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = TemporaryDirectory()
        cls.database = FluxDatabase(Path(cls.tmp.name) / "flux.duckdb")
        cls.database.init()
        seed(cls.database)
        content = build_avd_workbook(cls.database, AvdFilters.parse(days=DAYS, now=NOW), headroom_percent=10)
        cls.book = load_workbook(BytesIO(content))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def rows(self, sheet):
        return [[cell.value for cell in row] for row in self.book[sheet].iter_rows()]

    def find(self, sheet, label, column=1):
        for row in self.rows(sheet):
            if len(row) >= column and row[column - 1] == label:
                return row
        self.fail(f"{label!r} not on {sheet}")

    def test_every_sheet_is_present(self):
        self.assertEqual(self.book.sheetnames, list(SHEETS))
        self.assertEqual(workbook_filename(NOW.date()), "flux-avd-estate-2026-09-18.xlsx")

    def test_summary_headline_matches_the_estate(self):
        today = self.find("Summary", "AVD today")
        self.assertEqual(today[1], 336.0)
        self.assertEqual(today[2], round(336.0 * 365 / 12 / DAYS, 2))
        self.assertEqual(today[3], round(336.0 * 365 / DAYS))
        pools = self.find("Summary", "Host pools (session hosts, disks, NICs)")
        self.assertEqual(pools[1], 225.0)
        self.assertIn("5 hosts billed; 2 not in the current register", pools[4])
        reductions = self.find("Summary", "Reductions already measured")
        self.assertLess(reductions[1], 0)
        planning = next(row for row in self.rows("Summary") if isinstance(row[0], str) and row[0].startswith("Planning figure"))
        self.assertIn("+10%", planning[0])
        self.assertTrue(any(isinstance(row[0], str) and row[0].startswith("1. Cost:") for row in self.rows("Summary")))
        self.assertTrue(any(isinstance(row[0], str) and "Backup vaults outside" in row[0] for row in self.rows("Summary")))

    def test_host_pools_sheet(self):
        erp = self.find("Host pools", "erp-fd")
        self.assertEqual(erp[4], 4)      # hosts billed
        self.assertEqual(erp[5], 2)      # not in register
        self.assertEqual(erp[6], 201.0)  # direct
        self.assertEqual(erp[8], 90.0)   # profile storage
        self.assertEqual(erp[10], 291.0)
        planner = self.find("Host pools", "planner")
        self.assertEqual(planner[19], "yes")
        total = self.find("Host pools", "All host pools")
        self.assertEqual(total[10], 225.0)

    def test_profile_storage_sheet(self):
        row = self.find("Profile storage", "vdiprofiles")
        self.assertEqual(row[5], 1000.0)
        self.assertEqual(row[6], 100.0)
        self.assertAlmostEqual(row[7], 0.10, places=3)
        self.assertEqual(row[11], "erp-fd; planner")
        self.assertEqual(row[12], "resource group")
        self.assertGreater(row[14], 0)

    def test_daily_and_users_sheets(self):
        dates = [row[0] for row in self.rows("Daily cost") if isinstance(row[0], str) and row[0].startswith("2026-")]
        self.assertEqual(dates, ["2026-09-14", "2026-09-15", "2026-09-16"])
        self.assertTrue(self.book["Daily cost"]._charts)
        ann = self.find("Users", "ann@example.test")
        self.assertGreater(ann[1], 0)
        self.assertEqual(ann[4], "erp-fd")

    def test_demand_and_hosts_sheets(self):
        occupied = self.find("Demand & licensing", "Occupied desktops")
        self.assertGreaterEqual(occupied[1], 2)
        self.assertTrue(any(row[0] == "erp-fd" for row in self.rows("Demand & licensing")))
        host = self.find("Session hosts", "h-1")
        self.assertEqual(host[1], "erp-fd")



class WorkbookWordingTest(unittest.TestCase):
    def test_no_users_column_shows_unmeasured_pools(self):
        from api.avd_workbook import _no_users
        self.assertEqual(_no_users({"idle": True, "users": 0}), "yes")
        self.assertEqual(_no_users({"idle": False, "idleUnmeasured": True, "users": 0}), "unmeasured")
        self.assertEqual(_no_users({"idle": False, "idleUnmeasured": False, "users": 3}), "")

    def test_method_note_does_not_claim_every_subscription(self):
        from api.avd_cost import LAG_TOLERANCE_DAYS
        from api.avd_workbook import _method_notes
        note = _method_notes({"window": {"start": "2026-09-14", "end": "2026-09-16", "days": 3}, "summary": {}})[0]
        self.assertNotIn("every AVD subscription has", note)
        self.assertIn(f"within {LAG_TOLERANCE_DAYS} days of the newest", note)
        self.assertIn("left out", note)

if __name__ == "__main__":
    unittest.main()
