"""Commitment optimizer correctness fixes found while writing the user guide.

- A manual run returns the run detail the page renders (see
  tests/test_optimizer_endpoint.py for the HTTP shape).
- Status separates the newest run from the newest completed run, so a
  failed run never hides the last good one.
- The manifest leaves out lines an administrator rejected and counts them.
- commitments_current checks inventory age; rightsizing_confident checks the
  share of modeled VM spend with a settled classification.
- Commitment utilization arrives from Azure as a percentage.
- A missing list price is not fabricated as 1.2x the contracted rate.
- 3-year retail reservation rates are collected and priced.

The seeded database fixtures are shared with test_commitment_optimizer_pipeline.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

from api import commitment_optimizer_pipeline as pipeline
from api.commitment_optimizer_pipeline import (
    build_hourly_usage,
    build_price_book,
    generate_purchase_manifest,
    load_existing_commitments,
    optimizer_status,
    record_recommendation_decision,
    retail_fallback_prices,
    run_commitment_optimization,
)
from api.config import settings
from api.database import utc_now
from api.pricing import AzureRetailPriceProvider
# A module import, not the TestCase: a TestCase bound to a name here would be
# collected and run a second time as part of this module.
from tests import test_commitment_optimizer_pipeline as fixtures

SUB = fixtures.SUB


@contextmanager
def configured(name: str, value):
    """Temporarily override one frozen Settings field."""
    original = getattr(settings, name)
    object.__setattr__(settings, name, value)
    try:
        yield
    finally:
        object.__setattr__(settings, name, original)


def vm_resource_id(vm: int) -> str:
    return (
        f"/subscriptions/{SUB}/resourcegroups/rg/providers"
        f"/microsoft.compute/virtualmachines/vm-{vm}"
    )


class _OptimizerFixture(unittest.TestCase):
    """The pipeline tests' seeding helpers, without their test methods."""

    setUp = fixtures.CommitmentOptimizerPipelineTests.setUp
    tearDown = fixtures.CommitmentOptimizerPipelineTests.tearDown
    _seed_focus = fixtures.CommitmentOptimizerPipelineTests._seed_focus
    _seed_price_sheet = fixtures.CommitmentOptimizerPipelineTests._seed_price_sheet
    _seed_retail = fixtures.CommitmentOptimizerPipelineTests._seed_retail
    _seed_commitment_feeds = (
        fixtures.CommitmentOptimizerPipelineTests._seed_commitment_feeds
    )
    _seed_rightsizing = fixtures.CommitmentOptimizerPipelineTests._seed_rightsizing

    def _seed_all(self, **focus) -> None:
        self._seed_focus(vms_per_hour=4, **focus)
        self._seed_price_sheet()
        self._seed_retail()
        self._seed_commitment_feeds()
        self._seed_rightsizing()

    def _run(self, **kwargs):
        kwargs.setdefault("lookback_days", 10)
        return run_commitment_optimization(
            self.database, requested_by="tester", **kwargs
        )

    @staticmethod
    def _gate(result, name):
        return next(gate for gate in result["gates"] if gate["name"] == name)

    def _recorded_run(self, *, status="completed", started_at=None, error=""):
        run_id = f"opt-{uuid4()}"
        pipeline._insert_run(
            self.database,
            run_id=run_id,
            requested_by="tester",
            started_at=started_at or utc_now(),
            status="running",
            risk_profile="balanced",
            term="P1Y",
            lookback_days=10,
        )
        if status != "running":
            pipeline._complete_run(
                self.database,
                run_id,
                status=status,
                readiness="REVIEW_REQUIRED" if status == "completed" else "BLOCKED",
                summary={},
                gates=[],
                error=error,
                currency="USD",
                recommended_portfolio="blended" if status == "completed" else "",
            )
        return run_id


class ManifestExcludesRejectedLinesTests(_OptimizerFixture):
    def _line(self, run_id, suffix, action, commitment_type):
        return {
            "recommendationId": f"{run_id}-{suffix}",
            "runId": run_id,
            "scenarioId": "blended",
            "action": action,
            "commitmentType": commitment_type,
            "sku": "Standard_D4s_v5" if commitment_type == "reservation" else "",
            "region": "eastus" if commitment_type == "reservation" else "",
            "flexibilityGroup": "",
            "quantity": 1.0 if commitment_type == "reservation" else 0.0,
            "normalizedQuantity": 4.0,
            "hourlyCommitment": 0.5 if commitment_type == "savings_plan" else 0.0,
            "term": "P1Y",
            "scope": "Shared",
            "expectedCost": 100.0,
            "expectedSavings": 10.0,
            "utilization": 0.9,
            "waste": 0.0,
            "coverage": 0.5,
            "confidence": "directional",
            "rationale": "fixture",
            "evidence": {},
            "status": (
                "review_required"
                if action in ("buy_now", "review")
                else "informational"
            ),
        }

    def test_rejected_lines_are_left_out_and_counted(self):
        run_id = self._recorded_run()
        pipeline._insert_recommendations(
            self.database,
            run_id,
            [
                self._line(run_id, "approved", "review", "reservation"),
                self._line(run_id, "rejected", "review", "reservation"),
                self._line(run_id, "undecided", "buy_now", "savings_plan"),
                self._line(run_id, "remainder", "no_action", "payg_remainder"),
            ],
        )
        record_recommendation_decision(
            self.database, f"{run_id}-approved", decision="approved", actor="admin"
        )
        record_recommendation_decision(
            self.database, f"{run_id}-rejected", decision="rejected", actor="admin"
        )

        manifest = generate_purchase_manifest(self.database, run_id, actor="tester")

        kept = {line["recommendationId"] for line in manifest["json"]["purchases"]}
        self.assertEqual(kept, {f"{run_id}-approved", f"{run_id}-undecided"})
        self.assertEqual(manifest["json"]["excludedRejectedLines"], 1)
        self.assertEqual(manifest["excludedRejectedLines"], 1)
        csv_rows = manifest["csv"].strip().splitlines()
        self.assertEqual(len(csv_rows), 1 + 2)  # header + kept lines

    def test_manifest_without_decisions_counts_zero(self):
        run_id = self._recorded_run()
        pipeline._insert_recommendations(
            self.database,
            run_id,
            [self._line(run_id, "only", "review", "reservation")],
        )
        manifest = generate_purchase_manifest(self.database, run_id, actor="tester")
        self.assertEqual(len(manifest["json"]["purchases"]), 1)
        self.assertEqual(manifest["json"]["excludedRejectedLines"], 0)


class DefaultRunTests(_OptimizerFixture):
    def test_failed_newer_run_does_not_replace_the_completed_run(self):
        completed = self._recorded_run(started_at=utc_now() - timedelta(minutes=5))
        failed = self._recorded_run(status="failed", error="price sheet exploded")

        status = optimizer_status(self.database)

        self.assertEqual(status["latestRun"]["runId"], failed)
        self.assertEqual(status["latestRun"]["status"], "failed")
        self.assertEqual(status["latestRun"]["error"], "price sheet exploded")
        self.assertEqual(status["latestCompletedRun"]["runId"], completed)

    def test_running_newer_run_does_not_replace_the_completed_run(self):
        completed = self._recorded_run(started_at=utc_now() - timedelta(minutes=5))
        running = self._recorded_run(status="running")

        status = optimizer_status(self.database)

        self.assertEqual(status["latestRun"]["runId"], running)
        self.assertEqual(status["latestCompletedRun"]["runId"], completed)

    def test_no_completed_run_yet(self):
        self._recorded_run(status="failed", error="boom")
        self.assertIsNone(optimizer_status(self.database)["latestCompletedRun"])


class CommitmentsCurrentGateTests(_OptimizerFixture):
    def test_fresh_inventory_passes_and_states_its_age(self):
        self._seed_all()
        result = self._run()
        gate = self._gate(result, "commitments_current")
        self.assertTrue(gate["passed"], gate)
        self.assertIn("Reservation inventory was last imported 0.0 days ago", gate["detail"])
        self.assertIn("at most 3 days", gate["detail"])
        self.assertEqual(result["readiness"], "PURCHASE_READY", result["gates"])

    def test_inventory_older_than_the_limit_fails(self):
        self._seed_all()
        with self.database.connect() as db:
            db.execute(
                "UPDATE source_sync_state "
                "SET observed_at = observed_at - INTERVAL 5 DAY "
                "WHERE source = 'Commitments'"
            )
        result = self._run()
        gate = self._gate(result, "commitments_current")
        self.assertFalse(gate["passed"])
        self.assertIn("Reservation inventory was last imported 5.0 days ago, which is too old", gate["detail"])
        self.assertEqual(result["readiness"], "REVIEW_REQUIRED")
        self.assertEqual(
            result["summary"]["commitmentInventoryAgeDays"]["reservations"], 5.0
        )

    def test_limit_is_configurable(self):
        self._seed_all()
        with self.database.connect() as db:
            db.execute(
                "UPDATE source_sync_state "
                "SET observed_at = observed_at - INTERVAL 5 DAY "
                "WHERE source IN ('Commitments', 'SavingsPlans')"
            )
        with configured("commitment_optimizer_commitments_max_age_days", 7.0):
            gate = self._gate(self._run(), "commitments_current")
        self.assertTrue(gate["passed"], gate)

    def test_never_imported_savings_plan_inventory_fails(self):
        self._seed_focus(vms_per_hour=4)
        self._seed_price_sheet()
        self._seed_retail()
        self._seed_rightsizing()
        self.database.store_commitments(f"commitments-{uuid4()}", [], [])
        gate = self._gate(self._run(), "commitments_current")
        self.assertFalse(gate["passed"])
        self.assertIn("Savings Plan inventory has never been imported", gate["detail"])


class RightsizingConfidentGateTests(_OptimizerFixture):
    def _classify(self, statuses: dict[int, str]) -> None:
        run_id = f"rr-{uuid4()}"
        with self.database.connect() as db:
            for vm, status in statuses.items():
                db.execute(
                    """
                    INSERT INTO rightsizing_recommendation_snapshots VALUES (
                        ?, ?, ?, ?, ?, 'Test subscription', 'rg-test',
                        'eastus', '', ?, 'Standard_D4s_v5',
                        '', 30, 'covered', 'azure_monitor',
                        40.0, 60.0, 40.0, 1000.0, 1000.0, 92.0, NULL, 'USD',
                        '', 'fixture', '{}', 'test-method'
                    )
                    """,
                    [
                        run_id,
                        datetime(2026, 7, 10, tzinfo=timezone.utc),
                        vm_resource_id(vm),
                        f"vm-{vm}",
                        SUB,
                        status,
                    ],
                )

    def _seed_without_rightsizing(self) -> None:
        self._seed_focus(vms_per_hour=4)
        self._seed_price_sheet()
        self._seed_retail()
        self._seed_commitment_feeds()

    def test_half_the_spend_classified_meets_the_default_threshold(self):
        self._seed_without_rightsizing()
        # Every seeded VM has the same hourly spend.
        self._classify({
            0: "no_opportunity",
            1: "candidate",
            2: "warming_up",
            3: "insufficient_telemetry",
        })
        result = self._run()
        gate = self._gate(result, "rightsizing_confident")
        self.assertTrue(gate["passed"], gate)
        self.assertIn("50.0%", gate["detail"])
        coverage = result["summary"]["rightsizingCoverage"]
        self.assertEqual(coverage["sharePercent"], 50.0)
        self.assertEqual(coverage["vmCount"], 4)
        self.assertEqual(coverage["classifiedVmCount"], 2)
        self.assertEqual(coverage["basis"], "spend")

    def test_unsettled_classifications_do_not_count(self):
        self._seed_without_rightsizing()
        self._classify({
            0: "partial_telemetry",
            1: "warming_up",
            2: "warming_up",
            3: "insufficient_telemetry",
        })
        result = self._run()
        gate = self._gate(result, "rightsizing_confident")
        self.assertFalse(gate["passed"])
        self.assertIn("25.0%", gate["detail"])
        self.assertIn(
            "defer", [rec["action"] for rec in result["recommendations"]]
        )

    def test_one_row_elsewhere_in_the_estate_no_longer_passes(self):
        # The old check passed as soon as any right-sizing row existed.
        self._seed_without_rightsizing()
        with self.database.connect() as db:
            db.execute(
                """
                INSERT INTO rightsizing_recommendation_snapshots VALUES (
                    'rr-other', ?, '/subscriptions/x/resourcegroups/y/providers/microsoft.compute/virtualmachines/elsewhere',
                    'elsewhere', 'x', 'Other', 'y', 'eastus', 'resize',
                    'candidate', 'Standard_D4s_v5', 'Standard_D2s_v5', 30,
                    'covered', 'azure_monitor', 3.0, 9.0, 40.0, 1000.0,
                    1000.0, 92.0, 20.0, 'USD', '', 'fixture', '{}', 'test-method'
                )
                """,
                [datetime(2026, 7, 10, tzinfo=timezone.utc)],
            )
        gate = self._gate(self._run(), "rightsizing_confident")
        self.assertFalse(gate["passed"])
        self.assertIn("0.0%", gate["detail"])

    def test_threshold_is_configurable(self):
        self._seed_without_rightsizing()
        self._classify({0: "no_opportunity", 1: "warming_up", 2: "warming_up", 3: "warming_up"})
        with configured("commitment_optimizer_rightsizing_min_coverage_percent", 20.0):
            gate = self._gate(self._run(), "rightsizing_confident")
        self.assertTrue(gate["passed"], gate)

    def test_structural_gates_say_they_are_not_evaluated(self):
        self._seed_all()
        result = self._run()
        for name in (
            "no_focus_double_count",
            "software_excluded",
            "baselines_not_mixed",
        ):
            self.assertIn("Structural, not evaluated per run", self._gate(result, name)["detail"])
        self.assertIn(
            "Not yet evaluated",
            self._gate(result, "price_dates_cover_purchase")["detail"],
        )


class UtilizationUnitTests(_OptimizerFixture):
    def test_percentage_becomes_a_fraction(self):
        self.assertAlmostEqual(pipeline._utilization_fraction(68.4), 0.684)
        self.assertEqual(pipeline._utilization_fraction(0), 0.0)
        self.assertIsNone(pipeline._utilization_fraction(None))

    def _ladder(self, *, reservation_utilization=None, sp_utilization=None):
        self._seed_focus()
        self._seed_price_sheet()
        self._seed_retail()
        expiry = (utc_now() + timedelta(days=20)).date().isoformat()
        self._seed_commitment_feeds(
            reservation=(
                {"quantity": 1, "expiryDate": expiry, "utilization": reservation_utilization}
                if reservation_utilization is not None
                else None
            ),
            sp_hourly=0.05 if sp_utilization is not None else None,
            sp_expiry=expiry,
            sp_utilization=sp_utilization,
        )
        result = self._run()
        return [
            rec
            for rec in result["recommendations"]
            if rec["evidence"].get("trigger") == "commitment_expiry"
        ]

    def test_reservation_at_30_percent_is_allowed_to_expire(self):
        # Azure reports 30.0 for 30%. Compared raw with the 0.4 threshold it
        # was "not underutilized", so the reservation was told to renew.
        ladder = self._ladder(reservation_utilization=30.0)
        self.assertEqual([rec["action"] for rec in ladder], ["allow_expiry"])
        self.assertAlmostEqual(ladder[0]["utilization"], 0.3)
        self.assertIn("30-day utilization 30%", ladder[0]["rationale"])

    def test_reservation_at_68_percent_renews(self):
        ladder = self._ladder(reservation_utilization=68.4)
        self.assertEqual([rec["action"] for rec in ladder], ["renew"])

    def test_savings_plan_at_25_percent_is_allowed_to_expire(self):
        ladder = self._ladder(sp_utilization=25.0)
        self.assertEqual(
            [(rec["commitmentType"], rec["action"]) for rec in ladder],
            [("savings_plan", "allow_expiry")],
        )


class ListPriceTests(_OptimizerFixture):
    def _usage(self):
        now = utc_now()
        return build_hourly_usage(
            self.database,
            now - timedelta(days=30),
            now,
            build_price_book(self.database),
            "USD",
            set(),
        )

    def _zero_list_cost(self):
        # CSP exports carry list_cost = 0 on most rows.
        with self.database.connect() as db:
            db.execute("UPDATE focus_cost_charges SET list_cost = 0")

    def test_missing_list_price_is_valued_at_the_contracted_rate(self):
        self._seed_focus(vms_per_hour=2)
        self._seed_price_sheet()
        self._zero_list_cost()
        usage = self._usage()
        self.assertTrue(usage["lines"])
        for line in usage["lines"]:
            self.assertAlmostEqual(line.list_payg_rate, line.contracted_payg_rate)
        self.assertEqual(usage["stats"]["listPriceMissingRows"], len(usage["lines"]))

    def test_a_real_list_price_is_kept(self):
        self._seed_focus(vms_per_hour=2)
        self._seed_price_sheet()
        usage = self._usage()
        for line in usage["lines"]:
            self.assertAlmostEqual(line.list_payg_rate, 0.24)
        self.assertEqual(usage["stats"]["listPriceMissingRows"], 0)

    def test_non_vm_rows_do_not_count_as_savings_plan_eligible(self):
        # A compute row outside the Virtual Machines meter category can still
        # carry a Savings Plan rate in the price book, but its UsageLine is
        # built with sp_eligible=False. The counter must agree with the line.
        self._seed_focus(vms_per_hour=2)
        self._seed_price_sheet()
        vm_usage = self._usage()
        self.assertGreater(vm_usage["stats"]["spEligibleRows"], 0)
        with self.database.connect() as db:
            db.execute(
                "UPDATE focus_cost_charges SET meter_category = 'Virtual Machines Licenses'"
            )
        usage = self._usage()
        self.assertTrue(usage["lines"])
        self.assertFalse(any(line.sp_eligible for line in usage["lines"]))
        self.assertEqual(usage["stats"]["spEligibleRows"], 0)
        self.assertEqual(usage["stats"]["riEligibleRows"], 0)

    def test_list_esr_is_not_invented(self):
        self._seed_focus(vms_per_hour=2)
        self._seed_price_sheet()
        self._seed_retail()
        self._seed_commitment_feeds()
        self._zero_list_cost()
        payg = self._run()["summary"]["portfolios"]["payg"]
        # With no list price the list baseline equals the contracted one; the
        # old 1.2x fallback reported a 16.7% list ESR for paying list price.
        self.assertEqual(payg["listEsr"], 0.0)
        self.assertEqual(payg["listEquivCost"], payg["paygEquivCost"])


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class ThreeYearRetailRateTests(_OptimizerFixture):
    PRICE_SHEET_3Y = (
        fixtures.PRICE_SHEET_CSV
        + "m-d4,D4s v5,Compute,Virtual Machines Dsv5,SKU-D4,1 Hour,"
        "SavingsPlan,0.05,0.12,0.12,USD,3 Years\n"
    )

    @patch("api.pricing.urlopen")
    def test_collector_reads_the_3_year_meter_from_the_same_response(self, mock_urlopen):
        base = {
            "serviceName": "Virtual Machines",
            "armRegionName": "westus3",
            "armSkuName": "Standard_D2s_v5",
            "tierMinimumUnits": 0,
            "currencyCode": "USD",
            "effectiveStartDate": "2026-01-01T00:00:00Z",
            "meterName": "D2s v5",
            "productName": "Virtual Machines Dsv5 Series",
        }
        mock_urlopen.return_value = FakeResponse({
            "Items": [
                {**base, "type": "Consumption", "unitOfMeasure": "1 Hour",
                 "meterId": "payg", "retailPrice": 0.10},
                {**base, "type": "Reservation", "unitOfMeasure": "1 Hour",
                 "reservationTerm": "1 Year", "meterId": "ri-1y",
                 "retailPrice": 500.0},
                {**base, "type": "Reservation", "unitOfMeasure": "1 Hour",
                 "reservationTerm": "3 Years", "meterId": "ri-3y",
                 "retailPrice": 1080.0},
            ],
            "NextPageLink": None,
        })
        result = AzureRetailPriceProvider(request_delay_ms=0).fetch_one({
            "region": "westus3",
            "targetSku": "Standard_D2s_v5",
            "operatingSystem": "linux",
            "licenseModel": "linux",
            "priceProfile": "linux",
            "currency": "USD",
        })
        self.assertEqual(mock_urlopen.call_count, 1)
        self.assertEqual(result["ri1YearUpfront"], 500.0)
        self.assertEqual(result["ri3YearUpfront"], 1080.0)
        self.assertEqual(result["ri3YearMonthly"], 30.0)
        self.assertEqual(result["raw"]["reservation3Year"]["meterId"], "ri-3y")
        self.assertEqual(result["raw"]["reservation1Year"]["meterId"], "ri-1y")

    def _seed_retail_raw(self, raw: dict) -> None:
        with self.database.connect() as db:
            db.execute(
                """
                INSERT INTO retail_price_snapshots VALUES (
                    ?, ?, 'eastus', 'Standard_D4s_v5', 'linux', '', 'linux',
                    'USD', 'matched', 0.12, 87.6, 87.6, 0.0, 43.8, 525.6,
                    47.45, 730.0, 'm-d4', 'D4s v5', 'Virtual Machines Dsv5',
                    'D4s v5', '1 Hour', ?, 1, 'test', '', '', ?
                )
                """,
                [
                    f"retail-{uuid4()}",
                    datetime(2026, 7, 10, tzinfo=timezone.utc),
                    datetime(2026, 6, 1, tzinfo=timezone.utc),
                    json.dumps(raw),
                ],
            )

    def test_3_year_rate_is_priced_into_the_catalog(self):
        self._seed_retail_raw({"reservation3Year": {"retailPrice": 1051.2}})
        prices = retail_fallback_prices(self.database)
        # 1051.20 over 36 months is 29.20 a month, 0.04 an hour at 730 hours.
        self.assertAlmostEqual(prices[("eastus", "standard_d4s_v5")]["riHourly3y"], 0.04)
        catalog = load_existing_commitments(
            self.database, build_price_book(self.database), prices, "P3Y"
        )["catalog"]
        self.assertEqual(len(catalog), 1)
        self.assertAlmostEqual(catalog[0].hourly_rate_p3y, 0.04)
        self.assertAlmostEqual(catalog[0].hourly_rate_p1y, 0.06)

    def _seed_3_year_run(self, raw: dict) -> None:
        self._seed_focus(vms_per_hour=4)
        path = fixtures.Path(self.temp.name) / "pricesheet-3y.csv"
        path.write_text(self.PRICE_SHEET_3Y, encoding="utf-8")
        self.database.store_price_sheet([path])
        self._seed_retail_raw(raw)
        self._seed_commitment_feeds()
        self._seed_rightsizing()

    def test_3_year_run_is_no_longer_blocked(self):
        self._seed_3_year_run({"reservation3Year": {"retailPrice": 1051.2}})
        result = self._run(term="P3Y")
        self.assertTrue(self._gate(result, "catalog_purchasable")["passed"], result["gates"])
        self.assertNotEqual(result["readiness"], "BLOCKED", result["gates"])
        for rec in result["recommendations"]:
            if rec["commitmentType"] == "reservation" and rec["action"] in ("buy_now", "review"):
                self.assertEqual(rec["term"], "P3Y")
                self.assertGreater(rec["expectedCost"], 0)

    def test_without_a_3_year_rate_the_catalog_gate_still_blocks(self):
        self._seed_3_year_run({})
        result = self._run(term="P3Y")
        self.assertFalse(self._gate(result, "catalog_purchasable")["passed"])
        self.assertEqual(result["readiness"], "BLOCKED")


if __name__ == "__main__":
    unittest.main()
