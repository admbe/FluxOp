"""A VM placement's modeled figures survive saves that do not move it, and
board exports carry them back in on import.

The figures (validated baseline, modeled commitment, modeled plan saving,
valuation status) were modeled for one lane or bucket. Saving a note or a
decision used to wipe them, and exports never carried them, so Savings Plan
candidate and decommission savings vanished from the board totals.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from api.database import FluxDatabase

CHECKOUT_KEY = (
    "/subscriptions/00000000-0000-0000-0000-000000000001/resourcegroups/"
    "flux-demo/providers/microsoft.compute/virtualmachines/checkout-api"
)

FIGURES = {
    "refMonthlyPayg": 200.0,
    "refMonthlyCommitment": 150.0,
    "refMonthlySavings": 50.0,
    "economicsStatus": "modeled-retail-reconciled",
}


class PlacementEconomicsTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "plan.duckdb")
        self.database.init()
        self.database.seed_demo()

    def tearDown(self):
        self.temp.cleanup()

    def _import(self, payload, **options):
        return self.database.import_rightsizing_plan(payload, **options)

    def _place_with_figures(self, bucket_key="__savingsplan__", buckets=None):
        report = self._import({
            "buckets": buckets or {},
            "assignments": {"lm-1": bucket_key},
            "vmMeta": {"lm-1": {"decision": "Needs discussion", "note": "modeled", **FIGURES}},
            "log": [],
            "vms": [{"id": "lm-1", "vmName": "checkout-api"}],
        })
        self.assertEqual(report["matched"], 1)
        return report["boardId"]

    def _assignment(self, board_id):
        return self.database.rightsizing_plan_board(board_id)["assignments"][CHECKOUT_KEY]

    def _assert_figures(self, assignment):
        for field, value in FIGURES.items():
            self.assertEqual(assignment[field], value, field)

    def _assert_cleared(self, assignment):
        self.assertIsNone(assignment["refMonthlyPayg"])
        self.assertIsNone(assignment["refMonthlyCommitment"])
        self.assertIsNone(assignment["refMonthlySavings"])
        self.assertEqual(assignment["economicsStatus"], "")

    def test_import_restores_per_vm_figures(self):
        board_id = self._place_with_figures()
        self._assert_figures(self._assignment(board_id))
        summary = self.database.rightsizing_plan_board(board_id)["summary"]
        self.assertEqual(summary["savingsPlanMonthlySavings"], 50.0)

    def test_note_or_decision_change_keeps_figures(self):
        board_id = self._place_with_figures()
        self.database.assign_rightsizing_vms(
            [{
                "vmKey": CHECKOUT_KEY,
                "vmName": "checkout-api",
                "bucketKey": "__savingsplan__",
                "decision": "Confirmed",
                "note": "approved by the application owner",
            }],
            board_id=board_id,
            actor="alice",
        )
        assignment = self._assignment(board_id)
        self.assertEqual(assignment["decision"], "Confirmed")
        self.assertEqual(assignment["note"], "approved by the application owner")
        self._assert_figures(assignment)
        summary = self.database.rightsizing_plan_board(board_id)["summary"]
        self.assertEqual(summary["savingsPlanMonthlySavings"], 50.0)
        self.assertEqual(summary["plannedMonthlySavings"], 50.0)

    def test_move_to_another_lane_clears_figures(self):
        board_id = self._place_with_figures()
        self.database.assign_rightsizing_vms(
            [{"vmKey": CHECKOUT_KEY, "vmName": "checkout-api", "bucketKey": "__review__"}],
            board_id=board_id,
            actor="bob",
        )
        self._assert_cleared(self._assignment(board_id))
        summary = self.database.rightsizing_plan_board(board_id)["summary"]
        self.assertEqual(summary["savingsPlanMonthlySavings"], 0.0)

    def test_move_between_buckets_clears_figures_but_staying_keeps_them(self):
        board_id = self._place_with_figures(
            bucket_key="eastus2|Standard_D4s_v5",
            buckets={
                "eastus2|Standard_D4s_v5": {
                    "region": "eastus2", "sku": "Standard_D4s_v5",
                    "strategy": "1-year reservation",
                },
            },
        )
        board = self.database.rightsizing_plan_board(board_id)
        current = board["assignments"][CHECKOUT_KEY]["bucketKey"]
        self._assert_figures(board["assignments"][CHECKOUT_KEY])

        self.database.assign_rightsizing_vms(
            [{"vmKey": CHECKOUT_KEY, "vmName": "checkout-api", "bucketKey": current, "note": "same bucket"}],
            board_id=board_id,
        )
        self._assert_figures(self._assignment(board_id))

        other = self.database.save_rightsizing_bucket(
            {"boardId": board_id, "region": "eastus2", "sku": "Standard_D2s_v5"}
        )
        self.database.assign_rightsizing_vms(
            [{"vmKey": CHECKOUT_KEY, "vmName": "checkout-api", "bucketKey": other["bucketKey"]}],
            board_id=board_id,
        )
        assignment = self._assignment(board_id)
        self.assertEqual(assignment["note"], "same bucket")
        self._assert_cleared(assignment)

    def test_export_round_trip_is_lossless(self):
        board_id = self._place_with_figures()
        board = self.database.rightsizing_plan_board(board_id)
        # The same envelope exportPlan() in RightsizingPlanPage.tsx builds.
        assignments, vm_meta = {}, {}
        for vm_key, assignment in board["assignments"].items():
            assignments[vm_key] = assignment["bucketKey"]
            vm_meta[vm_key] = {
                "decision": assignment["decision"],
                "note": assignment["note"],
                "refMonthlyPayg": assignment["refMonthlyPayg"],
                "refMonthlyCommitment": assignment["refMonthlyCommitment"],
                "refMonthlySavings": assignment["refMonthlySavings"],
                "economicsStatus": assignment["economicsStatus"],
            }
        exported = {
            "boardName": board["boardName"],
            "buckets": {},
            "assignments": assignments,
            "vmMeta": vm_meta,
            "log": [],
            "vms": [
                {
                    "id": vm["vmKey"],
                    "vmName": vm["name"],
                    "subscriptionName": vm["subscriptionName"],
                    "resourceGroup": vm["resourceGroup"],
                    "region": vm["region"],
                }
                for vm in board["vms"]
            ],
        }
        report = self._import(exported, new_board_name="Round trip")
        copy = self.database.rightsizing_plan_board(report["boardId"])
        self._assert_figures(copy["assignments"][CHECKOUT_KEY])
        self.assertEqual(
            copy["summary"]["plannedMonthlySavings"],
            board["summary"]["plannedMonthlySavings"],
        )

    def test_board_vms_carry_their_classification_status(self):
        board = self.database.rightsizing_plan_board()
        for vm in board["vms"]:
            self.assertIn("rightsizingStatus", vm)
            self.assertIsInstance(vm["rightsizingStatus"], str)


if __name__ == "__main__":
    unittest.main()
