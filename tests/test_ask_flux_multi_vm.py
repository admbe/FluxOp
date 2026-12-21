"""Ask Flux multi-server questions: one get_fleet_telemetry call resolves a
list of named servers, and get_vm_commitment_estimate prices the planned SKU.

Production transcripts (2026-09) show six named servers costing 11-12 tool
calls (search_inventory + get_resource_telemetry per VM) and ending in a
tool_limit failure. Everything here runs on a temporary DuckDB; no model,
Azure, or real estate data is involved.
"""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from api.config import Settings
from api.database import FluxDatabase
from api.intelligence_assistant import (
    DUCKDB_TOOL_NAMES,
    SYSTEM_PROMPT,
    TOOL_DEFINITIONS,
    GovernedToolExecutor,
)
from api.telemetry_store import FLEET_NAME_LIMIT, _requested_names, _short_name
from api.vm_commitment_estimate import ITEM_LIMIT, normalize_items, vm_commitment_estimate


SUBSCRIPTION = "00000000-0000-0000-0000-00000000a5c1"


def vm_id(name: str) -> str:
    return (
        f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg-eval/providers/"
        f"Microsoft.Compute/virtualMachines/{name}"
    )


def resource(name: str, sku: str, region: str, raw: dict) -> dict:
    return {
        "resourceId": vm_id(name),
        "name": name,
        "resourceType": "microsoft.compute/virtualmachines",
        "subscriptionId": SUBSCRIPTION,
        "subscriptionName": "Evaluation",
        "resourceGroup": "rg-eval",
        "region": region,
        "sku": sku,
        "tags": {},
        "raw": raw,
    }


def summary(name: str, source: str, metric: str, unit: str, **values) -> dict:
    end = datetime(2026, 9, 12, tzinfo=timezone.utc)
    return {
        "resourceId": vm_id(name),
        "source": source,
        "metric": metric,
        "unit": unit,
        "windowStart": end - timedelta(days=14),
        "windowEnd": end,
        "sampleCount": 336,
        "coveragePercent": 96.0,
        **values,
    }


class _DatabaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "multi-vm.duckdb")
        self.database.init()
        self.settings = Settings(
            intelligence_ai_enabled=True,
            intelligence_ai_provider="deepseek",
            deepseek_api_key="test-only",
            intelligence_ai_tool_cache_seconds=0,
        )
        self.tools = GovernedToolExecutor(self.database, self.settings)

    def tearDown(self):
        self.temp.cleanup()


class FleetTelemetryNamesTests(_DatabaseTest):
    def setUp(self):
        super().setUp()
        month_start = datetime(2026, 9, 1).date()
        self.database.store_snapshot(
            "inventory",
            [
                resource(
                    "AZWEVALAPP01", "Standard_D4s_v5", "westus3",
                    {"computerName": "AZWEVALAPP01.corp.example", "powerState": "PowerState/running"},
                ),
                resource(
                    "azwevaldb02", "Standard_E4s_v5", "eastus2",
                    {"computerName": "azwevaldb02", "powerState": "PowerState/deallocated"},
                ),
                # No Resource Graph extras at all: rows written before the
                # computerName projection existed look like this.
                resource("azwevalweb03", "Standard_B2ms", "westus3", {}),
            ],
            costs=[
                {
                    "resourceId": vm_id("AZWEVALAPP01"), "subscriptionId": SUBSCRIPTION,
                    "amount": 120.0, "costType": "ActualCost", "currency": "USD",
                    "periodStart": month_start.isoformat(),
                    "periodEnd": (month_start + timedelta(days=11)).isoformat(),
                },
            ],
            cost_scopes=[(SUBSCRIPTION, "ActualCost")],
        )
        azure_run = self.database.start_telemetry_run("azure_monitor", "test")
        self.database.store_telemetry_summaries(azure_run, [
            summary("AZWEVALAPP01", "azure_monitor", "Percentage CPU", "Percent", average=10.0, p95=20.0, maximum=40.0),
            summary("AZWEVALAPP01", "azure_monitor", "Disk Read Operations/Sec", "CountPerSecond", average=12.0, p95=30.0, maximum=80.0),
            summary("AZWEVALAPP01", "azure_monitor", "Disk Write Operations/Sec", "CountPerSecond", average=5.0, p95=15.0, maximum=40.0),
            summary("azwevalweb03", "azure_monitor", "Percentage CPU", "Percent", average=3.0, p95=6.0, maximum=9.0),
        ])
        self.database.finish_telemetry_run(azure_run, "succeeded", 2, "")
        guest_run = self.database.start_telemetry_run("logicmonitor", "test")
        self.database.store_telemetry_summaries(guest_run, [
            summary("AZWEVALAPP01", "logicmonitor", "Memory Used Percentage", "Percent", average=45.0, p95=60.0, maximum=70.0),
            summary("AZWEVALAPP01", "logicmonitor", "Disk Read Bytes/Sec", "BytesPerSecond", average=400.0, p95=1000.0, maximum=2000.0),
            summary("AZWEVALAPP01", "logicmonitor", "Disk Write Bytes/Sec", "BytesPerSecond", average=200.0, p95=500.0, maximum=900.0),
        ])
        self.database.finish_telemetry_run(guest_run, "succeeded", 1, "")
        with self.database.connect() as db:
            db.execute(
                """
                INSERT INTO rightsizing_recommendation_snapshots VALUES (
                    'run-1', ?, ?, 'AZWEVALAPP01', ?, 'Evaluation', 'rg-eval',
                    'westus3', 'rightsizing', 'candidate', 'Standard_D4s_v5',
                    'Standard_D2s_v5', 14, 'covered', 'azure_monitor',
                    20.0, 40.0, 60.0, 1000.0, 500.0, 96.0, 52.5, 'USD',
                    'retail', 'CPU p95 20% over 14 days.', '{}', 'test-v1'
                )
                """,
                [datetime(2026, 9, 12, tzinfo=timezone.utc), vm_id("AZWEVALAPP01").lower(), SUBSCRIPTION],
            )

    def test_names_resolve_by_vm_name_or_computer_name_ignoring_case_and_domain(self):
        report = self.database.fleet_telemetry(
            names=["azwevalapp01.corp.example", "AZWEVALDB02", "nope-99.corp.example"],
        )
        self.assertEqual(
            sorted(item["name"] for item in report["items"]),
            ["AZWEVALAPP01", "azwevaldb02"],
        )
        self.assertEqual(report["unmatched"], ["nope-99"])
        self.assertEqual(report["requestedNames"], ["azwevalapp01", "azwevaldb02", "nope-99"])
        self.assertFalse(report["truncated"])
        self.assertTrue(any("nope-99" in item and "never estimate" in item for item in report["limitations"]))
        self.assertEqual(report["filters"]["names"], ["azwevalapp01", "azwevaldb02", "nope-99"])

    def test_computer_name_alone_finds_a_vm_whose_resource_name_differs(self):
        # The guest host name is the one people quote from a ticket; the
        # inventory name is what the platform calls it.
        self.database.store_snapshot("renamed", [
            resource("vm-legacy-0042", "Standard_D2s_v5", "westus3", {"computerName": "LIMSCONN100.corp.example"}),
        ])
        report = self.database.fleet_telemetry(names=["limsconn100"])
        self.assertEqual([item["name"] for item in report["items"]], ["vm-legacy-0042"])
        self.assertEqual(report["items"][0]["computerName"], "LIMSCONN100.corp.example")
        self.assertEqual(report["unmatched"], [])

    def test_per_vm_fields_carry_disk_memory_power_state_cost_and_rightsizing(self):
        report = self.database.fleet_telemetry(names=["AZWEVALAPP01", "azwevalweb03", "azwevaldb02"])
        by_name = {item["name"]: item for item in report["items"]}
        app = by_name["AZWEVALAPP01"]
        self.assertEqual((app["cpuAverage"], app["cpuP95"], app["cpuMaximum"]), (10.0, 20.0, 40.0))
        self.assertEqual((app["memoryAverage"], app["memoryP95"]), (45.0, 60.0))
        self.assertEqual((app["diskReadIopsP95"], app["diskWriteIopsP95"], app["diskTotalIopsP95"]), (30.0, 15.0, 45.0))
        self.assertEqual(
            (app["diskReadBytesPerSecP95"], app["diskWriteBytesPerSecP95"], app["diskThroughputBytesPerSecP95"]),
            (1000.0, 500.0, 1500.0),
        )
        self.assertEqual(sorted(app["telemetrySources"]), ["azure_monitor", "logicmonitor"])
        self.assertEqual(app["powerState"], "running")
        self.assertEqual(app["computerName"], "AZWEVALAPP01.corp.example")
        self.assertEqual(app["actualM2DCost"], 120.0)
        self.assertIsNotNone(app["actualMonthlyCostRunRate"])
        self.assertGreater(app["actualMonthlyCostRunRate"], app["actualM2DCost"])
        self.assertIn("actualLastMonthCost", app)
        # Deprecated aliases (removed next release) carry the same values.
        self.assertEqual(app["mtdActualCost"], app["actualM2DCost"])
        self.assertEqual(app["actualMonthlyCost"], app["actualMonthlyCostRunRate"])
        self.assertEqual(app["costCurrency"], "USD")
        self.assertEqual(app["rightsizingStatus"], "candidate")
        self.assertEqual(app["rightsizingTargetSku"], "Standard_D2s_v5")
        self.assertEqual(app["rightsizingMonthlySaving"], 52.5)
        self.assertEqual(app["telemetryStatus"], "covered")
        self.assertEqual(
            datetime.fromisoformat(app["windowStart"]).astimezone(timezone.utc),
            datetime(2026, 8, 29, tzinfo=timezone.utc),
        )

        web = by_name["azwevalweb03"]
        self.assertEqual(web["cpuP95"], 6.0)
        self.assertIsNone(web["diskReadIopsP95"])
        self.assertIsNone(web["diskTotalIopsP95"])
        self.assertIsNone(web["diskThroughputBytesPerSecP95"])
        self.assertIsNone(web["memoryP95"])
        self.assertEqual(web["powerState"], "unknown")
        self.assertEqual(web["computerName"], "")
        self.assertFalse(web["costAvailable"])
        self.assertEqual(web["rightsizingStatus"], "not_assessed")
        self.assertEqual(web["rightsizingTargetSku"], "")

        database = by_name["azwevaldb02"]
        self.assertEqual(database["powerState"], "deallocated")
        self.assertEqual(database["telemetryStatus"], "no_cpu_evidence")
        self.assertIn("disk", report["metricNotes"])
        self.assertIn("memory", report["metricNotes"])

    def test_resource_ids_match_exactly_and_unknown_ids_are_reported(self):
        wanted = vm_id("azwevaldb02").upper()
        report = self.database.fleet_telemetry(resource_ids=[wanted, "/subscriptions/x/none"])
        self.assertEqual([item["name"] for item in report["items"]], ["azwevaldb02"])
        self.assertEqual(report["unmatched"], ["/subscriptions/x/none"])

    def test_a_name_list_is_never_truncated_by_the_default_limit(self):
        report = self.database.fleet_telemetry(names=["AZWEVALAPP01", "azwevaldb02", "azwevalweb03"], limit=1)
        self.assertEqual(report["returned"], 3)
        self.assertFalse(report["truncated"])

    def test_without_names_the_fleet_view_is_unchanged(self):
        report = self.database.fleet_telemetry()
        self.assertEqual(report["returned"], 3)
        self.assertEqual(report["unmatched"], [])
        self.assertEqual(report["requestedNames"], [])
        self.assertEqual(report["filters"]["names"], [])

    def test_name_helpers(self):
        self.assertEqual(_short_name(" AZWAPP01.Corp.Example "), "azwapp01")
        self.assertEqual(_short_name(None), "")
        self.assertEqual(
            _requested_names(["A", "a.corp", "", None, "B"]),
            ["a", "b"],
        )
        self.assertEqual(len(_requested_names([f"vm{i}" for i in range(80)])), FLEET_NAME_LIMIT)

    def test_executor_accepts_a_list_or_a_comma_separated_string_and_bounds_it(self):
        listed = self.tools.execute("get_fleet_telemetry", {"names": ["AZWEVALAPP01", "missing"]})
        self.assertEqual([item["name"] for item in listed["items"]], ["AZWEVALAPP01"])
        self.assertEqual(listed["unmatched"], ["missing"])
        # Not every provider enforces array schemas client-side.
        joined = self.tools.execute("get_fleet_telemetry", {"names": "AZWEVALAPP01, azwevaldb02"})
        self.assertEqual(sorted(item["name"] for item in joined["items"]), ["AZWEVALAPP01", "azwevaldb02"])
        with self.assertRaisesRegex(ValueError, "at most 50"):
            self.tools.execute("get_fleet_telemetry", {"names": [f"vm{i}" for i in range(51)]})
        with self.assertRaisesRegex(ValueError, "list of strings"):
            self.tools.execute("get_fleet_telemetry", {"names": {"a": 1}})


RETAIL_COLUMNS = 28


class CommitmentEstimateTests(_DatabaseTest):
    def _seed_price(
        self, region, sku, profile, *, monthly=87.6, license_monthly=0.0,
        ri_1y_monthly=43.8, ri_1y_upfront=525.6, raw=None, currency="USD",
    ):
        with self.database.connect() as db:
            db.execute(
                """
                INSERT INTO retail_price_snapshots VALUES (
                    ?, ?, ?, ?, 'linux', '', ?, ?, 'matched',
                    ?, ?, ?, ?, ?, ?, 47.45, 730.0, 'm-1', 'D2s v5',
                    'Virtual Machines Dsv5 Series', 'D2s v5', '1 Hour', ?, 1,
                    'test', '', '', ?
                )
                """,
                [
                    f"retail-{uuid4()}",
                    datetime(2026, 9, 10, tzinfo=timezone.utc),
                    region, sku, profile, currency,
                    round(monthly / 730, 6), monthly, monthly - license_monthly,
                    license_monthly, ri_1y_monthly, ri_1y_upfront,
                    datetime(2026, 6, 1, tzinfo=timezone.utc),
                    json.dumps(raw if raw is not None else {}),
                ],
            )

    def test_three_year_reservation_is_priced_from_the_governed_snapshot(self):
        self._seed_price(
            "westus3", "Standard_D2s_v5", "linux",
            raw={"reservation3Year": {"retailPrice": 1051.2, "reservationTerm": "3 Years"}},
        )
        result = vm_commitment_estimate(
            self.database, [{"sku": "standard_d2s_v5", "region": "WestUS3", "quantity": 2, "label": "AZWEVALAPP01"}],
        )
        self.assertEqual(result["returned"], 1)
        self.assertEqual(result["unpriced"], [])
        item = result["items"][0]
        self.assertEqual(item["status"], "priced")
        self.assertEqual(item["label"], "AZWEVALAPP01")
        self.assertEqual(item["sku"], "Standard_D2s_v5")
        self.assertEqual(item["region"], "westus3")
        self.assertEqual(item["currency"], "USD")
        self.assertEqual(item["perUnit"]["paygMonthly"], 87.6)
        self.assertEqual(item["perUnit"]["ri1YearUpfront"], 525.6)
        self.assertEqual(item["perUnit"]["ri1YearMonthlyAmortized"], 43.8)
        self.assertEqual(item["perUnit"]["ri3YearUpfront"], 1051.2)
        self.assertEqual(item["perUnit"]["ri3YearMonthlyAmortized"], 29.2)
        totals = item["threeYearTotal"]
        self.assertEqual(totals["payg"], round(87.6 * 36 * 2, 2))
        self.assertEqual(totals["ri3Year"], round(1051.2 * 2, 2))
        self.assertEqual(totals["ri1YearRenewedThreeTimes"], round(525.6 * 3 * 2, 2))
        self.assertEqual(totals["ri3YearSavingsVsPayg"], round((87.6 * 36 - 1051.2) * 2, 2))
        self.assertEqual(totals["ri3YearSavingsVsPaygPercent"], 66.7)
        self.assertEqual(item["reservationTerm3Year"], "3 Years")
        self.assertEqual(
            datetime.fromisoformat(item["priceObservedAt"]).astimezone(timezone.utc),
            datetime(2026, 9, 10, tzinfo=timezone.utc),
        )
        self.assertIn("list prices", result["assumptions"]["basis"])
        self.assertEqual(result["limitations"], [])

    def test_license_component_is_added_to_amortized_reservation_figures(self):
        self._seed_price(
            "westus3", "Standard_D2s_v5", "windows", monthly=107.6, license_monthly=20.0,
            ri_1y_monthly=63.8, raw={"reservation3Year": {"retailPrice": 1051.2}},
        )
        item = vm_commitment_estimate(self.database, [{"sku": "Standard_D2s_v5", "region": "westus3"}])["items"][0]
        self.assertEqual(item["priceProfile"], "windows")
        self.assertEqual(item["perUnit"]["ri3YearMonthlyAmortized"], 49.2)
        self.assertEqual(item["threeYearTotal"]["ri3Year"], round(1051.2 + 20.0 * 36, 2))
        self.assertIn("license component", item["note"])

    def test_missing_three_year_meter_and_unknown_sku_are_disclosed(self):
        self._seed_price("westus3", "Standard_D2s_v5", "linux", raw={})
        result = vm_commitment_estimate(self.database, [
            {"sku": "Standard_D2s_v5", "region": "westus3"},
            {"sku": "Standard_D96s_v5", "region": "westus3", "label": "big"},
        ])
        self.assertEqual(result["items"][0]["status"], "no_3_year_rate")
        self.assertIsNone(result["items"][0]["perUnit"]["ri3YearUpfront"])
        self.assertIsNone(result["items"][0]["threeYearTotal"]["ri3Year"])
        self.assertEqual(result["items"][0]["perUnit"]["paygMonthly"], 87.6)
        self.assertEqual(len(result["unpriced"]), 1)
        self.assertEqual(result["unpriced"][0]["sku"], "Standard_D96s_v5")
        self.assertEqual(result["unpriced"][0]["label"], "big")
        self.assertEqual(len(result["limitations"]), 2)
        self.assertIn("Standard_D96s_v5 in westus3", result["limitations"][0])
        self.assertIn("3-year", result["limitations"][1])

    def test_default_region_and_price_profile_filter(self):
        self._seed_price("eastus2", "Standard_D2s_v5", "linux", raw={"reservation3Year": {"retailPrice": 900.0}})
        self._seed_price("eastus2", "Standard_D2s_v5", "windows", monthly=107.6, license_monthly=20.0, raw={"reservation3Year": {"retailPrice": 900.0}})
        both = vm_commitment_estimate(self.database, [{"sku": "Standard_D2s_v5"}], default_region="eastus2")
        self.assertEqual(sorted(item["priceProfile"] for item in both["items"]), ["linux", "windows"])
        linux_only = vm_commitment_estimate(
            self.database, [{"sku": "Standard_D2s_v5", "region": "eastus2", "priceProfile": "linux"}],
        )
        self.assertEqual([item["priceProfile"] for item in linux_only["items"]], ["linux"])

    def test_arguments_are_validated_with_correctable_messages(self):
        with self.assertRaisesRegex(ValueError, "items is required"):
            normalize_items([])
        with self.assertRaisesRegex(ValueError, "items is required"):
            normalize_items(None)
        with self.assertRaisesRegex(ValueError, f"At most {ITEM_LIMIT}"):
            normalize_items([{"sku": "s", "region": "r"}] * (ITEM_LIMIT + 1))
        with self.assertRaisesRegex(ValueError, "needs a sku"):
            normalize_items([{"region": "westus3"}])
        with self.assertRaisesRegex(ValueError, "needs a region"):
            normalize_items([{"sku": "Standard_D2s_v5"}])
        with self.assertRaisesRegex(ValueError, "quantity must be a whole number"):
            normalize_items([{"sku": "s", "region": "r", "quantity": "two"}])
        with self.assertRaisesRegex(ValueError, "between 1 and 10000"):
            normalize_items([{"sku": "s", "region": "r", "quantity": 0}])
        with self.assertRaisesRegex(ValueError, "must be an object"):
            normalize_items(["Standard_D2s_v5"])
        self.assertEqual(
            normalize_items([{"targetSku": " Standard_D2s_v5 ", "region": "WestUS3", "name": "vm-1"}])[0],
            {"sku": "Standard_D2s_v5", "region": "westus3", "quantity": 1, "priceProfile": "", "label": "vm-1"},
        )

    def test_tool_is_declared_governed_and_executes_through_the_executor(self):
        self._seed_price("westus3", "Standard_D2s_v5", "linux", raw={"reservation3Year": {"retailPrice": 1051.2}})
        self.assertIn("get_vm_commitment_estimate", DUCKDB_TOOL_NAMES)
        definition = next(
            item["function"] for item in TOOL_DEFINITIONS
            if item["function"]["name"] == "get_vm_commitment_estimate"
        )
        self.assertEqual(definition["parameters"]["required"], ["items"])
        self.assertEqual(definition["parameters"]["properties"]["items"]["maxItems"], ITEM_LIMIT)
        result = self.tools.execute(
            "get_vm_commitment_estimate",
            {"items": [{"sku": "Standard_D2s_v5", "region": "westus3", "quantity": 3}]},
        )
        self.assertEqual(result["items"][0]["threeYearTotal"]["ri3Year"], round(1051.2 * 3, 2))
        with self.assertRaisesRegex(ValueError, "items is required"):
            self.tools.execute("get_vm_commitment_estimate", {})
        with self.assertRaisesRegex(ValueError, "Arbitrary SQL"):
            self.tools.execute("get_vm_commitment_estimate", {"items": [], "sql": "select 1"})


class PromptAndToolContractTests(unittest.TestCase):
    def test_rule_17_requires_one_fleet_call_for_named_servers_with_an_example(self):
        prompt = " ".join(SYSTEM_PROMPT.split())
        self.assertIn("call get_fleet_telemetry ONCE with every name in `names`", prompt)
        self.assertIn("never call get_resource_telemetry per server", prompt)
        self.assertIn("Worked example", prompt)
        self.assertIn('names=["AZWAPP01", "AZWAPP02", "azwdb03.corp.example"]', prompt)
        self.assertIn("get_vm_commitment_estimate", prompt)
        self.assertIn("Three calls in total", prompt)
        # Rule numbering is load-bearing for the answer-first tests.
        self.assertEqual(
            re.findall(r"(?m)^(\d+)\. ", SYSTEM_PROMPT),
            [str(number) for number in range(1, 24)],
        )

    def test_fleet_tool_declares_names_and_resource_ids(self):
        definition = next(
            item["function"] for item in TOOL_DEFINITIONS
            if item["function"]["name"] == "get_fleet_telemetry"
        )
        properties = definition["parameters"]["properties"]
        self.assertEqual(properties["names"]["type"], "array")
        self.assertEqual(properties["names"]["maxItems"], FLEET_NAME_LIMIT)
        self.assertEqual(properties["resourceIds"]["type"], "array")
        self.assertIn("unmatched", definition["description"])
        self.assertIn("ONE call", definition["description"])


if __name__ == "__main__":
    unittest.main()
