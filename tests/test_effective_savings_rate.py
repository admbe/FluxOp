"""Effective savings rate: one like-for-like definition on every surface.

Regression for production ``/#/analytics?tab=canvas`` showing "Effective
savings rate -939.8% like-for-like · list on 9.3% of spend". The canvas
divided ``SUM(list_cost - effective_cost)`` by ``SUM(list_cost)`` trusting
SQL NULL to drop unpriced charges, but Azure FOCUS exports write
``ListCost = 0`` -- not an empty cell -- on charges with no list rate. Those
rows subtracted ~91% of spend from the numerator while adding nothing to the
denominator: ``1 - 10398/1000 = -939.8%`` where the like-for-like rate on the
priced 9.3% is ``1 - 967/1000 = 3.3%``.

ESR = 1 - effective / list over the SAME charges: usage only (no commitment
purchases or refunds), both costs present and positive. Coverage is shown
alongside; the rate is withheld -- never clamped -- when list cost or
coverage is too small, or the two columns cannot be on the same basis.
"""
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from api import commitment_optimizer as eng
from api.database import FluxDatabase
from api.semantic_layer import SemanticQuery, create_semantic_views
from tests.test_geography_report import seed_manifest

JULY_10 = datetime(2026, 7, 10, tzinfo=timezone.utc)
JULY_11 = datetime(2026, 7, 11, tzinfo=timezone.utc)


def seed(
    database: FluxDatabase,
    *,
    effective: float,
    list_cost: float | None,
    contracted: float | None = None,
    category: str = "Usage",
    billed: float | None = None,
    when: datetime = JULY_10,
    service: str = "Virtual Machines",
) -> None:
    """One synthetic FOCUS charge line (no real data)."""
    seed_manifest(database)
    with database.connect() as db:
        db.execute(
            """
            INSERT INTO focus_cost_charges (
                charge_id, manifest_id, charge_period_start, billed_cost,
                effective_cost, contracted_cost, list_cost,
                billing_currency, charge_category, charge_class,
                charge_frequency, charge_description, pricing_category,
                consumed_unit, pricing_unit, commitment_discount_id,
                commitment_discount_name, commitment_discount_category,
                commitment_discount_type, service_category, service_name,
                resource_id, resource_name, resource_type, resource_group,
                subscription_id, subscription_name, provider_name,
                publisher_name, region_name, sku_id, sku_price_id,
                meter_id, meter_name, meter_category, meter_subcategory,
                tags_json, raw_json
            ) VALUES (?, 'm1', ?, ?, ?, ?, ?, 'USD', ?, 'Standard',
                'Usage', 'test', 'Standard', 'Hours', 'Hours', '', '', '',
                '', 'Compute', ?, 'rid', 'res', 'type', 'rg', 'sub-1',
                'prod-sub', 'Microsoft', 'Microsoft', 'westus3', 'sku',
                'skuprice', 'meter', 'meter', 'cat', '', '{}', '{}')
            """,
            [
                str(uuid4()), when,
                effective if billed is None else billed,
                effective, contracted, list_cost, category, service,
            ],
        )
        db.commit()


def seed_production_shape(database: FluxDatabase) -> None:
    """The mix behind the -939.8% tile, scaled down."""
    # 9.3% of usage spend carries a list price, at 3.3% below list.
    seed(database, effective=967.0, list_cost=1000.0)
    # The rest: Azure writes ListCost as 0, not as an empty cell.
    seed(database, effective=9431.0, list_cost=0.0)


class SemanticEffectiveSavingsRateTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "esr.duckdb")
        self.database.init()

    def tearDown(self):
        self.temp.cleanup()

    def query(self, *measures: str, grain: str | None = None) -> list[dict]:
        # Build the governed views over the seeded rows explicitly; a fresh
        # file may not have run the materialized-table rebuild that does it.
        with self.database.connect() as db:
            create_semantic_views(db)
            db.commit()
        self.database._semantic_schema_cache = None
        result = self.database.run_semantic_query(
            SemanticQuery(
                model="focus_cost",
                measures=measures,
                grain=grain,
                start=date(2026, 7, 1),
                end=date(2026, 7, 31),
            )
        )
        names = [column["name"] for column in result["columns"]]
        return [dict(zip(names, row)) for row in result["rows"]]

    def test_zero_list_cost_rows_do_not_enter_the_rate(self):
        seed_production_shape(self.database)
        row = self.query("effective_savings_rate", "total_savings")[0]
        # Old math: 100 * (1000 - 10398) / 1000 = -939.8.
        self.assertAlmostEqual(row["effective_savings_rate"], 3.3, places=6)
        self.assertAlmostEqual(row["total_savings"], 33.0, places=6)

    def test_coverage_is_disclosed_on_the_same_charge_set(self):
        seed_production_shape(self.database)
        row = self.query(
            "priced_list_cost", "priced_effective_cost",
            "esr_coverage_percent",
        )[0]
        self.assertAlmostEqual(row["priced_list_cost"], 1000.0)
        self.assertAlmostEqual(row["priced_effective_cost"], 967.0)
        self.assertAlmostEqual(
            row["esr_coverage_percent"], 100 * 967 / 10398, places=6
        )

    def test_purchases_refunds_and_unused_commitment_are_excluded(self):
        seed_production_shape(self.database)
        # Reservation purchase: invoiced up front, amortized to usage rows.
        seed(
            self.database, category="Purchase", billed=5000.0,
            effective=0.0, list_cost=5000.0,
        )
        # Refund of an earlier purchase.
        seed(
            self.database, category="Purchase", billed=-800.0,
            effective=-800.0, list_cost=-800.0,
        )
        # Unused reservation hours: usage with no on-demand counterpart.
        seed(self.database, effective=120.0, list_cost=0.0)
        row = self.query("effective_savings_rate", "priced_list_cost")[0]
        self.assertAlmostEqual(row["effective_savings_rate"], 3.3, places=6)
        self.assertAlmostEqual(row["priced_list_cost"], 1000.0)

    def test_rate_is_withheld_not_clamped_when_bases_differ(self):
        # A per-unit list price beside an extended effective cost: no real
        # price is 97x list, so the rate is withheld rather than -9570%.
        seed(self.database, effective=967.0, list_cost=10.0)
        row = self.query("effective_savings_rate")[0]
        self.assertIsNone(row["effective_savings_rate"])

    def test_total_savings_is_withheld_whenever_the_rate_is(self):
        # total_savings summed list - effective over the like-for-like rows
        # without the rate's guards, so the canvas could show "-$957" beside
        # a withheld rate for the very same charges.
        cases = {
            "implausible": [dict(effective=967.0, list_cost=10.0)],
            "coverage_too_small": [
                dict(effective=90.0, list_cost=100.0),
                dict(effective=10000.0, list_cost=0.0),
            ],
            "list_too_small": [dict(effective=0.3, list_cost=0.5)],
        }
        for reason, rows in cases.items():
            with self.subTest(reason=reason):
                with self.database.connect() as db:
                    db.execute("DELETE FROM focus_cost_charges")
                    db.commit()
                for row in rows:
                    seed(self.database, **row)
                result = self.query("effective_savings_rate", "total_savings")[0]
                self.assertIsNone(result["effective_savings_rate"])
                self.assertIsNone(result["total_savings"])

    def test_total_savings_matches_the_rate_when_it_is_shown(self):
        seed_production_shape(self.database)
        row = self.query(
            "effective_savings_rate", "total_savings", "priced_list_cost"
        )[0]
        self.assertAlmostEqual(row["total_savings"], 33.0, places=6)
        self.assertAlmostEqual(
            100 * row["total_savings"] / row["priced_list_cost"],
            row["effective_savings_rate"],
            places=6,
        )

    def test_rate_is_withheld_when_coverage_is_too_small(self):
        seed(self.database, effective=90.0, list_cost=100.0)
        seed(self.database, effective=10000.0, list_cost=0.0)
        row = self.query("effective_savings_rate", "esr_coverage_percent")[0]
        self.assertIsNone(row["effective_savings_rate"])
        self.assertAlmostEqual(
            row["esr_coverage_percent"], 100 * 90 / 10090, places=6
        )

    def test_rate_is_withheld_without_any_list_price(self):
        seed(self.database, effective=500.0, list_cost=None)
        seed(self.database, effective=500.0, list_cost=0.0)
        row = self.query("effective_savings_rate", "esr_coverage_percent")[0]
        self.assertIsNone(row["effective_savings_rate"])
        self.assertEqual(row["esr_coverage_percent"], 0.0)

    def test_day_grain_withholds_only_the_implausible_day(self):
        seed(self.database, effective=80.0, list_cost=100.0, when=JULY_10)
        seed(self.database, effective=900.0, list_cost=100.0, when=JULY_11)
        rows = self.query("effective_savings_rate", grain="day")
        rates = [row["effective_savings_rate"] for row in rows]
        self.assertEqual(len(rates), 2)
        self.assertAlmostEqual(rates[0], 20.0, places=6)
        self.assertIsNone(rates[1])


class SemanticSavingsAmountTests(unittest.TestCase):
    """negotiated_discount and commitment_discount_savings: same rule, guards.

    Both summed a difference over every row, so a row with ListCost or
    ContractedCost written as 0 subtracted its whole cost. They now compare
    only usage charges where both columns are positive, and are NULL rather
    than a clamped number when the comparison cannot be trusted.
    """

    setUp = SemanticEffectiveSavingsRateTests.setUp
    tearDown = SemanticEffectiveSavingsRateTests.tearDown
    query = SemanticEffectiveSavingsRateTests.query

    def test_negotiated_discount_ignores_rows_without_a_list_price(self):
        # 10% negotiated off list.
        seed(self.database, list_cost=1000.0, contracted=900.0, effective=870.0)
        # ListCost written as 0: the old SUM(list_cost - contracted_cost)
        # subtracted this row's 9000 and reported -8900.
        seed(self.database, list_cost=0.0, contracted=9000.0, effective=9000.0)
        row = self.query("negotiated_discount")[0]
        self.assertAlmostEqual(row["negotiated_discount"], 100.0, places=6)

    def test_commitment_savings_ignore_rows_without_a_contracted_cost(self):
        # Reservation-covered usage, 30% below the negotiated rate.
        seed(self.database, list_cost=None, contracted=1000.0, effective=700.0)
        # ContractedCost written as 0: the old
        # SUM(contracted_cost - effective_cost) reported -4700.
        seed(self.database, list_cost=None, contracted=0.0, effective=5000.0)
        row = self.query("commitment_discount_savings")[0]
        self.assertAlmostEqual(
            row["commitment_discount_savings"], 300.0, places=6
        )

    def test_purchases_and_refunds_are_excluded(self):
        seed(self.database, list_cost=1000.0, contracted=900.0, effective=700.0)
        # Reservation purchase: contracted price, effective cost amortized
        # onto usage. The old math counted it as 5000 of commitment savings.
        seed(
            self.database, category="Purchase", billed=5000.0,
            list_cost=5000.0, contracted=5000.0, effective=0.0,
        )
        seed(
            self.database, category="Purchase", billed=-800.0,
            list_cost=-800.0, contracted=-800.0, effective=-800.0,
        )
        row = self.query("negotiated_discount", "commitment_discount_savings")[0]
        self.assertAlmostEqual(row["negotiated_discount"], 100.0, places=6)
        self.assertAlmostEqual(
            row["commitment_discount_savings"], 200.0, places=6
        )

    def test_mismatched_bases_are_withheld_not_clamped(self):
        # Per-unit prices beside extended costs: contracted 90x list,
        # effective 10x contracted. The old math reported -890 and -8100.
        seed(self.database, list_cost=10.0, contracted=900.0, effective=9000.0)
        row = self.query("negotiated_discount", "commitment_discount_savings")[0]
        self.assertIsNone(row["negotiated_discount"])
        self.assertIsNone(row["commitment_discount_savings"])

    def test_too_little_coverage_is_withheld(self):
        seed(self.database, list_cost=100.0, contracted=90.0, effective=81.0)
        # Contracted spend with no list price, and usage spend with no
        # contracted cost, each dwarf the comparable slice.
        seed(self.database, list_cost=0.0, contracted=10000.0, effective=0.0)
        seed(self.database, list_cost=None, contracted=0.0, effective=10000.0)
        row = self.query("negotiated_discount", "commitment_discount_savings")[0]
        self.assertIsNone(row["negotiated_discount"])
        self.assertIsNone(row["commitment_discount_savings"])

    def test_too_small_a_baseline_is_withheld(self):
        seed(self.database, list_cost=0.5, contracted=0.4, effective=0.3)
        row = self.query("negotiated_discount", "commitment_discount_savings")[0]
        self.assertIsNone(row["negotiated_discount"])
        self.assertIsNone(row["commitment_discount_savings"])

    def test_rate_and_amounts_share_one_guarded_expression(self):
        from api import savings_rate as esr

        self.assertEqual(
            esr.ESR_PERCENT_SQL,
            esr.guarded_savings_sql("list_cost", "effective_cost", percent=True),
        )
        self.assertEqual(
            esr.TOTAL_SAVINGS_SQL,
            esr.guarded_savings_sql("list_cost", "effective_cost"),
        )


class ReportEffectiveSavingsRateTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "esr.duckdb")
        self.database.init()

    def tearDown(self):
        self.temp.cleanup()

    def test_geography_esr_excludes_commitment_purchases(self):
        seed(self.database, effective=60.0, list_cost=100.0)
        # The purchase's list price has no effective counterpart; counting
        # it reported 1 - 60/600 = 90%.
        seed(
            self.database, category="Purchase", billed=500.0,
            effective=0.0, list_cost=500.0,
        )
        report = self.database.geography_cost_report()
        self.assertEqual(report["totals"]["esr"], 40.0)
        self.assertEqual(report["totals"]["pricedShare"], 100.0)
        self.assertEqual(report["pricingByGeo"]["wus3"]["esr"], 40.0)

    def test_focus_report_discount_excludes_purchases_and_refunds(self):
        seed(self.database, effective=60.0, list_cost=100.0)
        seed(
            self.database, category="Purchase", billed=500.0,
            effective=0.0, list_cost=500.0,
        )
        seed(
            self.database, category="Purchase", billed=-50.0,
            effective=-50.0, list_cost=-50.0,
        )
        pricing = self.database.focus_analytics_report(window_days=30)[
            "pricing"
        ]
        self.assertEqual(pricing["discountPercent"], 40.0)
        self.assertEqual(pricing["discountRealized"], 40.0)
        self.assertEqual(pricing["pricedSharePercent"], 100.0)

    def test_focus_report_withholds_an_implausible_discount(self):
        seed(self.database, effective=250.0, list_cost=10.0)
        pricing = self.database.focus_analytics_report(window_days=30)[
            "pricing"
        ]
        self.assertIsNone(pricing["discountPercent"])
        vm = next(
            row for row in pricing["byService"]
            if row["serviceName"] == "Virtual Machines"
        )
        self.assertIsNone(vm["discountPercent"])


class OptimizerEffectiveSavingsRateTests(unittest.TestCase):
    @staticmethod
    def usage(sku: str, *, payg: float, list_rate: float) -> eng.UsageLine:
        return eng.UsageLine(
            hour=datetime(2026, 7, 1, 0),
            sku=sku,
            region="eastus",
            flexibility_group=f"eastus:{sku}",
            quantity=1.0,
            contracted_payg_rate=payg,
            list_payg_rate=list_rate,
            sp_rate=payg,
        )

    def test_list_esr_compares_the_same_lines(self):
        lines = [
            self.usage("D4s_v5", payg=0.10, list_rate=0.125),
            # No list rate for this meter. Leaving it out of the list side
            # while its cost stays in the total reported -60%.
            self.usage("E4s_v5", payg=0.10, list_rate=0.0),
        ]
        metrics = eng.simulate_portfolio(lines, [], [], portfolio=eng.PAYG)
        self.assertAlmostEqual(metrics.total_cost, 0.20)
        self.assertAlmostEqual(metrics.list_equiv_cost, 0.225)
        self.assertAlmostEqual(metrics.list_esr, 0.025 / 0.225)
        self.assertAlmostEqual(metrics.contracted_esr, 0.0)

    def test_optimizer_uses_the_shared_formula(self):
        from api.savings_rate import savings_rate

        self.assertAlmostEqual(eng.effective_savings_rate(0.20, 0.115), 0.425)
        self.assertEqual(
            eng.effective_savings_rate(0.20, 0.115), savings_rate(0.20, 0.115)
        )
        # No baseline: an empty simulation has no savings to rate.
        self.assertEqual(eng.effective_savings_rate(0.0, 0.0), 0.0)


class LikeForLikeHelperTests(unittest.TestCase):
    def test_rate_and_coverage(self):
        from api.savings_rate import like_for_like_esr

        result = like_for_like_esr(1000.0, 967.0, usage_spend=10398.0)
        self.assertAlmostEqual(result.rate, 0.033)
        self.assertEqual(result.percent, 3.3)
        self.assertEqual(result.coverage_percent, 9.3)
        self.assertIsNone(result.withheld)

    def test_withheld_reasons(self):
        from api.savings_rate import like_for_like_esr

        cases = {
            "no_list_price": like_for_like_esr(0.0, 50.0, usage_spend=50.0),
            "list_too_small": like_for_like_esr(0.5, 0.4, usage_spend=0.4),
            "coverage_too_small": like_for_like_esr(
                100.0, 90.0, usage_spend=10090.0
            ),
            "implausible": like_for_like_esr(1000.0, 2500.0, usage_spend=2500.0),
        }
        for reason, result in cases.items():
            with self.subTest(reason=reason):
                self.assertIsNone(result.rate)
                self.assertIsNone(result.percent)
                self.assertEqual(result.withheld, reason)

    def test_paying_above_list_is_reported_not_hidden(self):
        from api.savings_rate import like_for_like_esr

        result = like_for_like_esr(1000.0, 1200.0, usage_spend=1200.0)
        self.assertAlmostEqual(result.rate, -0.2)
        self.assertIsNone(result.withheld)

    def test_unknown_usage_spend_skips_only_the_coverage_guard(self):
        from api.savings_rate import like_for_like_esr

        result = like_for_like_esr(1000.0, 600.0)
        self.assertAlmostEqual(result.rate, 0.4)
        self.assertIsNone(result.coverage)
        self.assertIsNone(like_for_like_esr(1000.0, 2500.0).rate)

    def test_core_formula(self):
        from api.savings_rate import savings_rate

        self.assertAlmostEqual(savings_rate(0.20, 0.115), 0.425)
        self.assertIsNone(savings_rate(0.0, 5.0))
        self.assertIsNone(savings_rate(-1.0, 5.0))


if __name__ == "__main__":
    unittest.main()
