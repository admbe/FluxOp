from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from api.database import FluxDatabase
from api.rightsizing_proposal import (
    FLUX_ACTOR,
    FLUX_BOARD_NAME,
    build_proposal,
    proposal_status,
)


def vm(name: str, sku: str, **overrides):
    value = {
        "vmKey": f"/subscriptions/sub/resourcegroups/rg/providers/vm/{name}",
        "name": name,
        "subscriptionName": "Production",
        "region": "westus3",
        "sku": sku,
        "action": "none",
        "targetSku": "",
        "reason": "",
        "windowDays": 90,
        "coveragePercent": 95.0,
        "noData": False,
        "observedMonthlyListCost": 100.0,
        "priceProfile": "linux",
        "licenseModel": "linux",
        "telemetrySource": "azure_monitor",
    }
    value.update(overrides)
    return value


class ProposalMathTests(unittest.TestCase):
    def build(self, vms, **overrides):
        inputs = {
            "waste_kinds_by_vm": {},
            "active_reservations": [],
            "reservation_recommendations": [],
            "retail_prices": {},
            "as_of": date(2026, 8, 4),
        }
        inputs.update(overrides)
        return build_proposal(vms, **inputs)

    def test_resize_action_uses_target_and_carries_performance_warning(self):
        result = self.build([
            vm(
                "api-1",
                "Standard_D8as_v5",
                action="resize",
                targetSku="Standard_D4as_v5",
            )
        ])
        self.assertEqual(result["buckets"][0]["sku"], "Standard_D4as_v5")
        self.assertIn("storage IOPS", result["assignments"][0]["note"])

    def test_shutdown_is_removed_before_commitment_baseline(self):
        result = self.build([vm("idle", "Standard_D2as_v5", action="shutdown")])
        self.assertEqual(result["assignments"][0]["bucketKey"], "__excluded__")
        self.assertEqual(result["counts"]["waste"], 1)
        self.assertEqual(result["buckets"], [])

    def test_isf_nets_existing_units_without_underbuying(self):
        result = self.build(
            [vm("small", "Standard_D2as_v5"), vm("large", "Standard_D4as_v5")],
            active_reservations=[{
                "sku": "Standard_D1as_v5",
                "region": "westus3",
                "quantity": 1,
                "expiryDate": "2027-11-01",
                "name": "existing-d1",
            }],
        )
        bucket = result["buckets"][0]
        self.assertEqual(bucket["sku"], "Standard_D4as_v5")
        self.assertEqual(bucket["refQuantity"], 2)
        self.assertIn("normalized units", bucket["note"])

    def test_retail_reconciliation_models_savings_and_ignores_advisor_totals(self):
        result = self.build(
            [vm("one", "Standard_D4as_v5"), vm("two", "Standard_D4as_v5")],
            retail_prices={
                ("westus3", "standard_d4as_v5", "linux"): {
                    "monthly_price": 100.0,
                    "monthly_compute_price": 100.0,
                    "monthly_license_price": 0.0,
                    "monthly_ri_1y": 60.0,
                    "ri_1y_upfront": 720.0,
                    "monthly_sp_1y": 70.0,
                    "license_model": "linux",
                }
            },
            reservation_recommendations=[{
                "region": "westus3",
                "sku": "Standard_D4as_v5",
                "term": "P1Y",
                "lookBack": "Last60Days",
                "recommendedQuantity": 2,
                "costWithoutCommitment": 2400,
                "costWithCommitment": 1800,
                "netSavings": 600,
            }],
        )
        bucket = result["buckets"][0]
        self.assertEqual(bucket["refMonthlyPayg"], 200.0)
        self.assertEqual(bucket["refMonthlyRi1y"], 120.0)
        self.assertEqual(bucket["refMonthlySavings"], 80.0)
        self.assertEqual(bucket["refRi1yUpfront"], 1440.0)
        self.assertIn("excluded from the savings total", bucket["note"])

    def test_plan_board_memoizes_vm_evidence_per_data_generation(self):
        """Second open of the same data generation must skip the evidence
        recompute (the query cost ~19s TTFB per open in production)."""
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "plan.duckdb")
            database.init()
            first = database.rightsizing_plan_board()
            self.assertIsNotNone(database._plan_vms_cache)
            fingerprint = database._plan_vms_cache[0]
            second = database.rightsizing_plan_board()
            self.assertEqual(first["vms"], second["vms"])
            self.assertEqual(database._plan_vms_cache[0], fingerprint)
            # A snapshot swap is a new data generation: cache must drop.
            database.attach_read_snapshot(None)
            self.assertIsNone(database._plan_vms_cache)

    def test_partial_reconciliation_claims_proportional_savings(self):
        """One unreconcilable member must not zero its reconciled siblings.

        Regression: bucket economics required every member to reconcile, so
        the 115-VM westus3 D-family bucket claimed \\$0 because a handful of
        deallocated or unattributed VMs failed the gate.
        """
        result = self.build(
            [
                vm("good", "Standard_D4as_v5", baselineSource="contracted"),
                vm("no-baseline", "Standard_D4as_v5",
                   observedMonthlyListCost=None),
            ],
            retail_prices={
                ("westus3", "standard_d4as_v5", "linux"): {
                    "monthly_price": 100.0,
                    "monthly_compute_price": 100.0,
                    "monthly_license_price": 0.0,
                    "monthly_ri_1y": 60.0,
                    "ri_1y_upfront": 720.0,
                    "monthly_sp_1y": 70.0,
                    "license_model": "linux",
                }
            },
        )
        bucket = result["buckets"][0]
        # Half the bucket's normalized units reconcile: baseline 100, a
        # proportional single purchased instance at 60, savings 40.
        self.assertEqual(bucket["refMonthlyPayg"], 100.0)
        self.assertEqual(bucket["refMonthlyRi1y"], 60.0)
        self.assertEqual(bucket["refMonthlySavings"], 40.0)
        # The purchase itself still covers the whole bucket.
        self.assertEqual(bucket["refQuantity"], 2)
        self.assertEqual(bucket["refRi1yUpfront"], 1440.0)
        self.assertIn("modeled on the 1 of 2 members", bucket["note"])
        self.assertIn("no-baseline", bucket["note"])
        self.assertIn("reconciled 1/2 members", bucket["refReservationCheck"])
        # The reconciled member's baseline came off the contracted rung and
        # says so.
        self.assertIn("negotiated contracted cost", bucket["note"])

    def test_shorter_valid_window_is_disclosed(self):
        result = self.build([vm("cyclical", "Standard_E2as_v5", windowDays=45)])
        self.assertIn("90-day", result["assignments"][0]["note"])

    def test_short_monitored_window_is_placed_with_provisional_warning(self):
        result = self.build([
            vm(
                "recently-monitored",
                "Standard_D4as_v5",
                windowDays=14,
                coveragePercent=95.0,
            )
        ])
        self.assertEqual(result["counts"]["noData"], 0)
        self.assertEqual(result["counts"]["provisional"], 1)
        self.assertEqual(result["counts"]["placed"], 1)
        self.assertEqual(len(result["buckets"]), 1)
        self.assertIn("14-day window", result["assignments"][0]["note"])

    def test_only_absent_cpu_telemetry_uses_no_data_lane(self):
        result = self.build([
            vm("unmonitored", "Standard_D4as_v5", noData=True, windowDays=None)
        ])
        self.assertEqual(result["counts"]["noData"], 1)
        self.assertEqual(result["assignments"][0]["bucketKey"], "__nodata__")

    def test_tagged_decommission_risk_uses_flexible_savings_plan(self):
        result = self.build([
            vm(
                "project-vm",
                "Standard_E2as_v5",
                decommissionRisk="environment=development",
            )
        ])
        self.assertEqual(
            result["assignments"][0]["bucketKey"], "__savingsplan__"
        )
        self.assertIn("environment=development", result["assignments"][0]["note"])

    def test_savings_plan_uses_reconciled_retail_rate(self):
        result = self.build(
            [vm(
                "project-vm",
                "Standard_E2as_v5",
                decommissionRisk="environment=development",
            )],
            retail_prices={
                ("westus3", "standard_e2as_v5", "linux"): {
                    "monthly_price": 100.0,
                    "monthly_sp_1y": 72.0,
                }
            },
        )
        assignment = result["assignments"][0]
        self.assertEqual(assignment["refMonthlyPayg"], 100.0)
        self.assertEqual(assignment["refMonthlyCommitment"], 72.0)
        self.assertEqual(assignment["refMonthlySavings"], 28.0)
        self.assertEqual(
            assignment["economicsStatus"], "modeled-retail-reconciled"
        )

    def test_family_price_proxy_keeps_eligible_vm_in_estimate(self):
        result = self.build(
            [vm("one", "Standard_D4as_v6")],
            retail_prices={
                # Azure has not returned v6 yet; cached v5 in the same
                # family/region is explicitly labelled and used as an estimate.
                ("westus3", "standard_d4as_v5", "linux"): {
                    "monthly_price": 100.0,
                    "monthly_compute_price": 100.0,
                    "monthly_license_price": 0.0,
                    "monthly_ri_1y": 60.0,
                    "ri_1y_upfront": 720.0,
                    "monthly_sp_1y": 70.0,
                },
            },
        )
        bucket = result["buckets"][0]
        self.assertEqual(bucket["refMonthlySavings"], 40.0)
        self.assertIn("same region family proxy", bucket["note"])

    def test_family_proxy_never_uses_a_different_vm_size(self):
        result = self.build(
            [vm("large", "Standard_D8as_v6")],
            retail_prices={
                ("westus3", "standard_d2as_v5", "linux"): {
                    "monthly_price": 50.0,
                    "monthly_license_price": 0.0,
                    "monthly_ri_1y": 30.0,
                },
                ("westus3", "standard_d8as_v5", "linux"): {
                    "monthly_price": 100.0,
                    "monthly_license_price": 0.0,
                    "monthly_ri_1y": 60.0,
                },
            },
        )
        self.assertEqual(result["buckets"][0]["refMonthlySavings"], 40.0)

    def test_generic_technical_review_stays_on_demand(self):
        result = self.build([
            vm("memory-risk", "Standard_E4as_v5", action="rightsizing_review")
        ])
        self.assertEqual(result["assignments"][0]["bucketKey"], "__review__")
        self.assertEqual(result["counts"]["savingsPlan"], 0)


class ClassificationPlacementTests(unittest.TestCase):
    """Placement follows the classification's status and kind, never its text.

    The proposal used to send a VM to Keep on demand whenever its reason
    mentioned "review" or "special". The classification's own wording for
    resize candidates, no_opportunity, needs_review and
    target_rate_unavailable all do, so most of the fleet landed there,
    right-sized VMs included. Several reasons below mention review or
    special handling on purpose.
    """

    REVIEW_TEXT = (
        "CPU p95 is 12.0%, at or below the governed 30.0% resize-review "
        "limit; special handling reviewed."
    )

    def build(self, vms):
        return build_proposal(
            vms,
            waste_kinds_by_vm={},
            active_reservations=[],
            reservation_recommendations=[],
            retail_prices={},
            as_of=date(2026, 9, 12),
        )

    def fleet(self):
        return [
            vm("resize", "Standard_D8as_v5", action="resize",
               targetSku="Standard_D4as_v5", rightsizingStatus="candidate",
               reason=self.REVIEW_TEXT),
            vm("rightsized", "Standard_E4as_v5",
               rightsizingStatus="no_opportunity",
               reason="CPU p95 is 55.0%, above the governed 30.0% "
                      "resize-review limit; special handling not needed."),
            vm("memory-bound", "Standard_M8ms",
               rightsizingStatus="no_opportunity",
               reason="Memory p95 is 91.0%, above the governed 80.0% "
                      "review threshold."),
            vm("disagree", "Standard_D2as_v5",
               rightsizingStatus="needs_review",
               reason="Telemetry sources materially disagree on CPU "
                      "utilization. Review source lineage before taking "
                      "action."),
            vm("no-target", "Standard_D16as_v5", action="rightsizing_review",
               rightsizingStatus="target_rate_unavailable",
               reason=self.REVIEW_TEXT),
            vm("new", "Standard_F4s_v2", rightsizingStatus="warming_up",
               windowDays=6, coveragePercent=40.0,
               reason="Telemetry has 6 days and 40.0% CPU coverage; more "
                      "evidence is required."),
            vm("no-memory", "Standard_L8s_v3",
               rightsizingStatus="partial_telemetry",
               reason="CPU and network are covered, but memory evidence is "
                      "required before recommending an action."),
            vm("dark", "Standard_B2ms",
               rightsizingStatus="insufficient_telemetry", windowDays=0,
               coveragePercent=None,
               reason="No successful governed telemetry observation is "
                      "available."),
            vm("idle", "Standard_D2as_v5", action="shutdown",
               rightsizingStatus="candidate", reason=self.REVIEW_TEXT),
            vm("future", "Standard_D4as_v5",
               rightsizingStatus="stale_telemetry",
               reason="A status this proposal has never seen."),
        ]

    def test_every_status_lands_in_its_lane(self):
        result = self.build(self.fleet())
        placement = {
            item["vmName"]: item["bucketKey"] for item in result["assignments"]
        }
        self.assertEqual(placement, {
            # Resize candidate: the bucket for its Advisor target SKU.
            "resize": "westus3|Standard_D4as_v5",
            # no_opportunity: the bucket for its current SKU.
            "rightsized": "westus3|Standard_E4as_v5",
            "memory-bound": "westus3|Standard_M8ms",
            # Open technical questions stay on demand.
            "disagree": "__review__",
            "no-target": "__review__",
            "future": "__review__",
            # Provisional evidence: current SKU, with a note.
            "new": "westus3|Standard_F4s_v2",
            "no-memory": "westus3|Standard_L8s_v3",
            "dark": "__nodata__",
            "idle": "__excluded__",
        })
        self.assertEqual(result["counts"], {
            "waste": 1,
            "noData": 1,
            "provisional": 2,
            "review": 3,
            "savingsPlan": 0,
            "placed": 5,
        })

    def test_notes_name_the_classification(self):
        notes = {
            item["vmName"]: item["note"]
            for item in self.build(self.fleet())["assignments"]
        }
        self.assertIn("still warming_up", notes["new"])
        self.assertIn("still partial_telemetry", notes["no-memory"])
        self.assertNotIn("Provisional", notes["rightsized"])
        self.assertIn("classification is needs_review", notes["disagree"])
        self.assertIn(
            "classification is target_rate_unavailable", notes["no-target"]
        )
        self.assertIn("stale_telemetry", notes["future"])

    def test_lifecycle_risk_still_precedes_keep_on_demand(self):
        result = self.build([
            vm("project", "Standard_E2as_v5",
               rightsizingStatus="needs_review",
               decommissionRisk="environment=development"),
        ])
        self.assertEqual(
            result["assignments"][0]["bucketKey"], "__savingsplan__"
        )

    def test_description_states_the_placement_rules(self):
        from api.rightsizing_proposal import BOARD_DESCRIPTION

        self.assertIn("never its reason text", BOARD_DESCRIPTION)
        self.assertIn("no_opportunity VMs in the bucket for their", BOARD_DESCRIPTION)


class ProposalRefreshIsolationTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "isolation.duckdb")
        self.database.init()

    def tearDown(self):
        self.temp.cleanup()

    def test_refresh_replaces_only_the_flux_proposal(self):
        human = self.database.create_rightsizing_board(
            "Planner board", actor="planner@example.com"
        )
        bucket = self.database.save_rightsizing_bucket({
            "boardId": human["id"],
            "region": "westus3",
            "sku": "Standard_D4as_v5",
            "refMonthlySavings": 75.0,
        })
        self.database.assign_rightsizing_vms(
            [{
                "vmKey": "/subscriptions/sub/resourcegroups/rg/providers/"
                         "microsoft.compute/virtualmachines/app-01",
                "vmName": "app-01",
                "bucketKey": bucket["bucketKey"],
                "note": "planner decision",
            }],
            board_id=human["id"],
            actor="planner@example.com",
        )
        before = self.database.rightsizing_plan_board(human["id"])
        log_before = self.database.rightsizing_plan_log(human["id"])

        for _ in range(2):
            self.database.replace_flux_proposal_board(
                board_name=FLUX_BOARD_NAME,
                description="Generated",
                actor=FLUX_ACTOR,
                buckets=[{"region": "westus3", "sku": "Standard_E4as_v5"}],
                assignments=[],
                summary_note="Proposal refreshed",
            )

        after = self.database.rightsizing_plan_board(human["id"])
        self.assertEqual(after["buckets"], before["buckets"])
        self.assertEqual(after["assignments"], before["assignments"])
        self.assertEqual(after["importedUnmatched"], before["importedUnmatched"])
        self.assertEqual(
            self.database.rightsizing_plan_log(human["id"]), log_before
        )


class ProposalPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "proposal.duckdb")
        self.database.init()

    def tearDown(self):
        self.temp.cleanup()

    def create_flux_board(self):
        return self.database.replace_flux_proposal_board(
            board_name=FLUX_BOARD_NAME,
            description="Generated",
            actor=FLUX_ACTOR,
            buckets=[{
                "region": "westus3",
                "sku": "Standard_D4as_v5",
                "strategy": "1-year reservation",
                "refQuantity": 2,
                "refMonthlyPayg": 200,
                "refMonthlyRi1y": 150,
                "refMonthlySavings": 50,
                "refReservationCheck": "Azure recommendation reconciled",
                "note": "Governed proposal",
            }],
            assignments=[],
            summary_note="Proposal refreshed",
        )

    def test_flux_board_is_read_only_but_copy_is_editable(self):
        board_id = self.create_flux_board()
        with self.assertRaisesRegex(PermissionError, "read-only"):
            self.database.rename_rightsizing_board(board_id, "Changed")
        with self.assertRaisesRegex(PermissionError, "read-only"):
            self.database.set_primary_rightsizing_board(board_id)
        with self.assertRaisesRegex(PermissionError, "read-only"):
            self.database.delete_rightsizing_board(board_id)

        copied = self.database.duplicate_rightsizing_board(
            board_id, "My approved plan", actor="planner@example.com"
        )
        renamed = self.database.rename_rightsizing_board(
            copied["id"], "FY27 approved plan"
        )
        self.assertEqual(renamed["name"], "FY27 approved plan")

    def test_refresh_stores_placements_with_distinct_ordered_timestamps(self):
        # Each placement's log row is stamped a microsecond after the last so
        # the decision log keeps the proposal's order. The timedelta that
        # stamping needs was lost from rightsizing_store's imports, and every
        # production refresh then died with NameError inside the write.
        app_key = (
            "/subscriptions/sub/resourcegroups/rg/providers/"
            "microsoft.compute/virtualmachines/app-01"
        )
        db_key = (
            "/subscriptions/sub/resourcegroups/rg/providers/"
            "microsoft.compute/virtualmachines/db-01"
        )
        assignments = [
            {
                "vmKey": app_key,
                "vmName": "app-01",
                "subscriptionName": "Production",
                "bucketKey": "westus3|Standard_D4as_v5",
                "decision": "Pending",
                "refMonthlyPayg": 200.0,
                "refMonthlyCommitment": 150.0,
                "refMonthlySavings": 50.0,
                "economicsStatus": "modeled",
            },
            {
                "vmKey": db_key,
                "vmName": "db-01",
                "subscriptionName": "Production",
                "bucketKey": "__savingsplan__",
                "decision": "Pending",
            },
        ]

        def refresh():
            return self.database.replace_flux_proposal_board(
                board_name=FLUX_BOARD_NAME,
                description="Generated",
                actor=FLUX_ACTOR,
                buckets=[{
                    "region": "westus3",
                    "sku": "Standard_D4as_v5",
                    "strategy": "1-year reservation",
                    "refMonthlySavings": 50,
                }],
                assignments=assignments,
                summary_note="Proposal refreshed",
            )

        board_id = refresh()
        log = self.database.rightsizing_plan_log(board_id)
        self.assertEqual(len(log), 3)
        self.assertEqual(len({entry["ts"] for entry in log}), 3)
        # Newest first: the summary is stamped after every placement.
        self.assertEqual(
            [entry["vmName"] for entry in log], ["", "db-01", "app-01"]
        )
        self.assertEqual(log[0]["note"], "Proposal refreshed")
        self.assertEqual(
            log[2]["toLabel"], f"{board_id}:westus3|Standard_D4as_v5"
        )
        self.assertEqual(log[1]["toLabel"], "__savingsplan__")

        board = self.database.rightsizing_plan_board(board_id)
        placed = {
            entry["vmKey"]: entry for entry in board["importedUnmatched"]
        }
        self.assertEqual(
            placed[app_key]["bucketKey"], f"{board_id}:westus3|Standard_D4as_v5"
        )
        self.assertEqual(placed[app_key]["refMonthlySavings"], 50.0)
        self.assertEqual(placed[db_key]["bucketKey"], "__savingsplan__")

        # A refresh replaces the proposal wholesale, never appends history.
        self.assertEqual(refresh(), board_id)
        self.assertEqual(len(self.database.rightsizing_plan_log(board_id)), 3)

    def test_generated_economics_are_persisted(self):
        board_id = self.create_flux_board()
        board = self.database.rightsizing_plan_board(board_id)
        bucket = board["buckets"][0]
        self.assertEqual(bucket["refMonthlyRi1y"], 150.0)
        self.assertEqual(bucket["refMonthlySavings"], 50.0)
        self.assertEqual(
            bucket["refReservationCheck"], "Azure recommendation reconciled"
        )


class ProposalCadenceTests(unittest.TestCase):
    def test_due_after_three_days(self):
        refreshed = datetime(2026, 8, 1, 4, 0, tzinfo=timezone.utc)

        class Database:
            def rightsizing_boards(self):
                return [{
                    "name": FLUX_BOARD_NAME,
                    "createdBy": FLUX_ACTOR,
                    "updatedAt": refreshed.isoformat(),
                }]

        self.assertFalse(
            proposal_status(Database(), now=refreshed + timedelta(hours=71))["due"]
        )
        self.assertTrue(
            proposal_status(Database(), now=refreshed + timedelta(hours=72))["due"]
        )


if __name__ == "__main__":
    unittest.main()
