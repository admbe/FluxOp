"""SQL posture: rules, collector (fake ARG/ARM/activity-log transports), store,
job, report section, workbook sheet and route.

Synthetic estate only: fictitious subscriptions, servers, logins and callers.
"""

import base64
import json
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlparse
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from api import sql_posture as posture
from api import sql_posture_store as store
from api.auth import AuthService
from api.config import Settings
from api.database import FluxDatabase
from api.sql_posture_collector import (
    ACTIVITY_API_VERSION,
    ADMIN_TYPE,
    ARM_API_VERSION,
    FIREWALL_TYPE,
    AAD_ONLY_TYPE,
    ArmClient,
    PostureConfig,
    collect_activity,
    collect_servers,
)
from api.sql_posture_job import run_sql_posture
from api.sql_workload_export import SHEETS, build_sql_workload_workbook
from api.sql_workload_report import build_report
from tests.test_sql_workloads import SQL_DB, SQL_SERVER, SUB, VM_HCEDB, VM_SQL01, seed_database

from api.disk_tiering_collector import ResourceGraphClient

UTC = timezone.utc
NOW = datetime(2026, 9, 16, 10, 0, tzinfo=UTC)
TODAY = NOW.date()
SUB2 = "sub-2"
SERVER2 = f"/subscriptions/{SUB2}/resourceGroups/apps-rg/providers/Microsoft.Sql/servers/sqlsrv-locked"
APP_ID = "11111111-2222-4333-8444-555555555555"


class Credential:
    def get_token(self, scope):
        return type("Token", (), {"token": "synthetic-token", "expires_on": 4102444800})()


def arg_server(server_id, **overrides):
    row = {
        "id": server_id,
        "name": server_id.rsplit("/", 1)[-1],
        "subscriptionId": server_id.split("/", 3)[2],
        "resourceGroup": server_id.split("/")[4],
        "location": "westeurope",
        "publicNetworkAccess": "Enabled",
        "minimalTlsVersion": "",
        "restrictOutboundNetworkAccess": "Disabled",
        "privateEndpointConnections": [],
        "administrators": None,
        "serverVersion": "12.0",
        "state": "Ready",
    }
    row.update(overrides)
    return row


def rule(name, start, end):
    return {"name": name, "properties": {"startIpAddress": start, "endIpAddress": end}}


def admin(login, principal_type="User"):
    return {
        "name": "ActiveDirectory",
        "properties": {"administratorType": "ActiveDirectory", "principalType": principal_type, "login": login, "sid": "00000000-0000-4000-8000-00000000abcd", "tenantId": "tenant-synthetic"},
    }


def aad_only(value):
    return {"name": "Default", "properties": {"azureADOnlyAuthentication": value}}


def event(event_id, resource_id, when, operation, caller, status="Succeeded"):
    return {
        "eventDataId": event_id,
        "eventTimestamp": when.strftime("%Y-%m-%dT%H:%M:%S.%f0Z"),
        "operationName": {"value": operation, "localizedValue": operation.rsplit("/", 1)[-1]},
        "status": {"value": status, "localizedValue": status},
        "subStatus": {"value": "", "localizedValue": ""},
        "caller": caller,
        "correlationId": f"corr-{event_id}",
        "resourceId": resource_id,
        "category": {"value": "Administrative", "localizedValue": "Administrative"},
        "level": "Informational",
        "subscriptionId": resource_id.split("/", 3)[2],
    }


class FakeAzure:
    """ARG (POST), ARM child GETs and the activity log, in the documented shapes."""

    def __init__(self, *, arg_children=None, arm_failures=(), arg_fail=False, activity_fail_subscriptions=(), events=None, page_size=100, arg_extended=None, arm_extended=None, vm_model=None):
        self.arg_children = arg_children or []
        self.arm_failures = set(arm_failures)
        self.arg_fail = arg_fail
        self.activity_fail = set(activity_fail_subscriptions)
        self.events = events or []
        self.page_size = page_size
        # Extended collection stubs: ARG rows for the registration/Arc/DB-child
        # queries, ARM lists keyed by (server_id, segment), and the VM model
        # GET payload. Defaults answer empty so the extended source succeeds
        # with zero rows unless a test stages richer data.
        self.arg_extended = arg_extended or []
        self.arm_extended = arm_extended or {}
        self.vm_model = vm_model if vm_model is not None else {
            "properties": {"storageProfile": {"osDisk": {"caching": "ReadWrite"}, "dataDisks": []}}
        }
        self.arg_children = arg_children or []
        self.arm_failures = set(arm_failures)
        self.arg_fail = arg_fail
        self.activity_fail = set(activity_fail_subscriptions)
        self.events = events or []
        self.page_size = page_size
        self.calls = []
        self.servers = {
            SQL_SERVER: arg_server(SQL_SERVER),
            SERVER2: arg_server(
                SERVER2, publicNetworkAccess="Disabled", minimalTlsVersion="1.2", restrictOutboundNetworkAccess="Enabled",
                privateEndpointConnections=[{"id": f"{SERVER2}/privateEndpointConnections/pe-1"}],
                administrators={"administratorType": "ActiveDirectory", "principalType": "Group", "login": "sql-admins", "sid": "sid-group", "azureADOnlyAuthentication": True},
            ),
        }
        self.children = {
            SQL_SERVER: {
                "firewallRules": [rule("AllowAllWindowsAzureIps", "0.0.0.0", "0.0.0.0"), rule("everyone", "0.0.0.0", "255.255.255.255"), rule("office", "203.0.113.10", "203.0.113.20")],
                "administrators": [admin("ext.contractor@example.com")],
                "azureADOnlyAuthentications": [aad_only(False)],
            },
            SERVER2: {"firewallRules": [], "administrators": [admin("sql-admins", "Group")], "azureADOnlyAuthentications": [aad_only(True)]},
        }

    def __call__(self, request):
        url = request.full_url
        self.calls.append((request.get_method(), url))
        parsed = urlparse(url)
        if "Microsoft.ResourceGraph" in parsed.path:
            body = json.loads(request.data.decode("utf-8"))
            if self.arg_fail:
                raise RuntimeError("HTTP 500: Resource Graph unavailable")
            if "firewallrules" in body["query"]:
                return {"data": self.arg_children}
            lowered = body["query"].lower()
            if "sqlvirtualmachines" in lowered or "azurearcdata" in lowered or "transparentdataencryption" in lowered:
                subscriptions = set(body["subscriptions"])
                return {"data": [item for item in self.arg_extended if str(item.get("subscriptionId") or "").lower() in subscriptions]}
            return {"data": [item for item in self.servers.values() if item["subscriptionId"] in body["subscriptions"]]}
        if "eventtypes/management/values" in parsed.path:
            return self._activity(parsed)
        segment = parsed.path.rsplit("/", 1)[-1]
        server_id = parsed.path.rsplit("/", 1)[0]
        query = parse_qs(parsed.query)
        assert query["api-version"] in ([ARM_API_VERSION], ["2023-07-01"], ["2024-01-01"]), query
        if (server_id, segment) in self.arm_failures:
            raise RuntimeError("HTTP 403: AuthorizationFailed")
        for known, children in self.children.items():
            if known.lower() == server_id.lower():
                if segment in children:
                    return {"value": children[segment]}
                stub = self.arm_extended.get((known.lower(), segment.lower()))
                if stub is not None:
                    return {"value": stub}
                return {"value": []}
        if "/virtualmachines/" in parsed.path.lower():
            return self.vm_model
        return {"value": []}

    def _activity(self, parsed):
        subscription_id = parsed.path.split("/")[2]
        query = parse_qs(parsed.query)
        assert query["api-version"] == [ACTIVITY_API_VERSION]
        if subscription_id in self.activity_fail:
            raise RuntimeError("HTTP 429: throttled")
        flt = query["$filter"][0]
        page = int(query.get("page", ["0"])[0])
        if "resourceProvider eq" in flt:
            provider = flt.split("resourceProvider eq '")[1].rstrip("'")
            matched = [item for item in self.events if f"/providers/{provider}/".lower() in item["resourceId"].lower() and item["subscriptionId"] == subscription_id]
        else:
            resource_id = flt.split("resourceId eq '")[1].rstrip("'")
            matched = [item for item in self.events if item["resourceId"].lower() == resource_id.lower()]
        start = page * self.page_size
        chunk = matched[start : start + self.page_size]
        payload = {"value": chunk}
        if len(matched) > start + self.page_size:
            payload["nextLink"] = f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{parsed.query}&page={page + 1}"
        return payload


def clients(fake):
    credential = Credential()
    return ResourceGraphClient(credential, transport=fake), ArmClient(credential, transport=fake)


class RuleTests(unittest.TestCase):
    def test_external_logins(self):
        self.assertTrue(posture.is_external_login("ext.contractor@example.com"))
        self.assertTrue(posture.is_external_login("EXT.Someone@example.com"))
        self.assertTrue(posture.is_external_login("partner_example.com#EXT#@example.onmicrosoft.com"))
        self.assertFalse(posture.is_external_login("sql-admins"))
        self.assertFalse(posture.is_external_login(""))

    def test_server_record_flags_the_exposed_server_and_clears_the_locked_one(self):
        fake = FakeAzure()
        exposed = posture.server_record(
            fake.servers[SQL_SERVER],
            firewall_rules=fake.children[SQL_SERVER]["firewallRules"],
            administrator=fake.children[SQL_SERVER]["administrators"][0],
            aad_only_row=fake.children[SQL_SERVER]["azureADOnlyAuthentications"][0],
            sources={"server": "arg", FIREWALL_TYPE: "arm"},
            subscription_labels={SUB: "Production"},
        )
        self.assertEqual(exposed["resourceId"], SQL_SERVER.lower())
        self.assertEqual(exposed["subscriptionName"], "Production")
        self.assertEqual(exposed["firewallRuleCount"], 3)
        self.assertTrue(exposed["allowAzureServicesRule"])
        self.assertEqual(exposed["openInternetRules"], 1)
        self.assertEqual(exposed["entraAdmin"]["login"], "ext.contractor@example.com")
        self.assertEqual(exposed["entraAdmin"]["principalType"], "User")
        self.assertNotIn("sid", exposed["entraAdmin"])
        self.assertIs(exposed["azureADOnlyAuthentication"], False)
        self.assertEqual(
            exposed["flags"],
            [posture.FLAG_PUBLIC_ACCESS, posture.FLAG_NO_TLS_MINIMUM, posture.FLAG_OUTBOUND_UNRESTRICTED,
             posture.FLAG_ALLOW_AZURE_SERVICES, posture.FLAG_OPEN_INTERNET, posture.FLAG_EXTERNAL_ADMIN, posture.FLAG_SQL_AUTH],
        )
        # Locked server: no child rows at all; the embedded administrator carries AAD-only.
        locked = posture.server_record(fake.servers[SERVER2], firewall_rules=[], administrator=None, aad_only_row=None, sources={"server": "arg"})
        self.assertEqual(locked["flags"], [])
        self.assertEqual(locked["privateEndpoints"], 1)
        self.assertEqual(locked["entraAdmin"]["login"], "sql-admins")
        self.assertIs(locked["azureADOnlyAuthentication"], True)
        # Unknown rules (ARM failed) and no administrator anywhere.
        unknown = posture.server_record(arg_server(SQL_SERVER, minimalTlsVersion="None"), firewall_rules=None, administrator=None, aad_only_row=None, sources={})
        self.assertIsNone(unknown["firewallRuleCount"])
        self.assertIn(posture.FLAG_NO_TLS_MINIMUM, unknown["flags"])
        self.assertIn(posture.FLAG_NO_ENTRA_ADMIN, unknown["flags"])
        self.assertNotIn(posture.FLAG_SQL_AUTH, unknown["flags"])

    def test_full_property_paths_are_read_too(self):
        raw = {"id": SQL_SERVER, "name": "sqlsrv-prod", "properties": {"publicNetworkAccess": "Disabled", "minimalTlsVersion": "1.2", "administrators": {"login": "sql-admins", "principalType": "Group", "azureADOnlyAuthentication": "true"}}}
        record = posture.server_record(raw, firewall_rules=[], administrator=None, aad_only_row=None, sources={})
        self.assertEqual(record["subscriptionId"], "sub-1")
        self.assertEqual(record["publicNetworkAccess"], "Disabled")
        self.assertIs(record["azureADOnlyAuthentication"], True)
        self.assertEqual(record["flags"], [posture.FLAG_OUTBOUND_UNRESTRICTED])

    def test_activity_event_cap_and_summary(self):
        events = [posture.activity_event(event(f"e{i}", SQL_SERVER, NOW - timedelta(hours=i), "Microsoft.Sql/servers/write", "ops@example.com")) for i in range(120)]
        events.append(posture.activity_event(event("e0", SQL_SERVER, NOW, "Microsoft.Sql/servers/write", "ops@example.com")))  # duplicate id
        events.append(posture.activity_event(event("db1", SQL_DB, NOW, "Microsoft.Sql/servers/databases/write", APP_ID)))
        self.assertIsNone(posture.activity_event({"eventDataId": "", "eventTimestamp": "x"}))
        kept = posture.cap_per_resource(events, 100)
        self.assertEqual(len(kept), 101)
        self.assertEqual(kept[0]["eventId"], "e0")
        summary = posture.summarize_activity(kept)
        self.assertEqual((summary["events"], summary["callers"], summary["resources"]), (101, 2, 2))
        self.assertEqual(summary["operations"][0], {"operation": "Microsoft.Sql/servers/write", "count": 100})
        self.assertEqual(summary["byCaller"][1], {"caller": APP_ID, "count": 1})

    def test_advisor_for_sql_matches_children_and_groups_by_category(self):
        rows = [
            {"recommendationId": "r1", "resourceId": SQL_SERVER, "category": "Security", "impact": "High", "problem": "Auditing off", "solution": "Enable auditing"},
            {"recommendationId": "r2", "resourceId": f"{SQL_SERVER}/databases/other-db", "category": "HighAvailability", "impact": "High", "problem": "No geo-replica", "solution": "Add one"},
            {"recommendationId": "r3", "resourceId": VM_SQL01, "category": "Cost", "impact": "Medium", "problem": "Underutilized", "solution": "Resize"},
            {"recommendationId": "r4", "resourceId": "/subscriptions/sub-1/resourceGroups/x/providers/Microsoft.Web/sites/app", "category": "Security", "impact": "High", "problem": "n/a", "solution": ""},
        ]
        result = posture.advisor_for_sql(rows, [SQL_SERVER.lower(), VM_SQL01.lower()])
        self.assertEqual([item["recommendationId"] for item in result["items"]], ["r1", "r2", "r3"])
        self.assertEqual(result["summary"], {"total": 3, "byCategory": {"Security": 1, "HighAvailability": 1, "Cost": 1}, "securityHigh": 1, "highAvailabilityHigh": 1})


class CollectorTests(unittest.TestCase):
    def test_arm_fallback_when_resource_graph_returns_no_child_rows(self):
        fake = FakeAzure()
        arg, arm = clients(fake)
        collection = collect_servers(arg, arm, [SUB, SUB2], config=PostureConfig(), subscription_labels={SUB: "Production"})
        self.assertEqual(len(collection.records), 2)
        self.assertEqual(collection.calls, 6)  # 3 child GETs per server
        self.assertEqual(collection.origin[FIREWALL_TYPE], {"arg": 0, "arm": 2, "unavailable": 0, "not_collected": 0})
        self.assertEqual(collection.arg_child_rows, {FIREWALL_TYPE: 0, ADMIN_TYPE: 0, AAD_ONLY_TYPE: 0})
        by_name = {item["name"]: item for item in collection.records}
        self.assertEqual(by_name["sqlsrv-prod"]["sources"][FIREWALL_TYPE], "arm")
        self.assertTrue(by_name["sqlsrv-prod"]["externalAdmin"])
        self.assertEqual(by_name["sqlsrv-locked"]["flags"], [])
        self.assertTrue(any(url.endswith(f"{SQL_SERVER}/firewallRules?api-version={ARM_API_VERSION}") for _, url in fake.calls))

    def test_resource_graph_child_rows_skip_the_arm_calls(self):
        children = [
            {"id": f"{SQL_SERVER}/firewallRules/AllowAllWindowsAzureIps", "name": "AllowAllWindowsAzureIps", "type": FIREWALL_TYPE, "properties": {"startIpAddress": "0.0.0.0", "endIpAddress": "0.0.0.0"}},
            {"id": f"{SQL_SERVER}/administrators/ActiveDirectory", "name": "ActiveDirectory", "type": ADMIN_TYPE, "properties": {"login": "partner_example.com#EXT#@example.onmicrosoft.com", "principalType": "User"}},
            {"id": f"{SQL_SERVER}/azureADOnlyAuthentications/Default", "name": "Default", "type": AAD_ONLY_TYPE, "properties": {"azureADOnlyAuthentication": False}},
        ]
        fake = FakeAzure(arg_children=children)
        arg, arm = clients(fake)
        collection = collect_servers(arg, arm, [SUB, SUB2], config=PostureConfig())
        self.assertEqual(collection.calls, 3)  # only the locked server needs ARM
        self.assertEqual(collection.arg_child_rows[FIREWALL_TYPE], 1)
        prod = next(item for item in collection.records if item["name"] == "sqlsrv-prod")
        self.assertEqual(prod["sources"][FIREWALL_TYPE], "arg")
        self.assertEqual(prod["firewallRuleCount"], 1)
        self.assertTrue(prod["allowAzureServicesRule"])
        self.assertTrue(prod["externalAdmin"])
        self.assertIn(posture.FLAG_SQL_AUTH, prod["flags"])

    def test_arm_failure_is_recorded_per_server_and_the_bound_skips_servers(self):
        fake = FakeAzure(arm_failures={(SQL_SERVER, "firewallRules")})
        arg, arm = clients(fake)
        collection = collect_servers(arg, arm, [SUB, SUB2], config=PostureConfig(max_servers=1))
        prod = next(item for item in collection.records if item["name"] == "sqlsrv-prod")
        self.assertEqual(prod["sources"][FIREWALL_TYPE], "unavailable")
        self.assertIsNone(prod["firewallRuleCount"])
        self.assertEqual(len(prod["errors"]), 1)
        self.assertIn("AuthorizationFailed", prod["errors"][0])
        locked = next(item for item in collection.records if item["name"] == "sqlsrv-locked")
        self.assertEqual(locked["sources"][FIREWALL_TYPE], "not_collected")
        self.assertEqual((collection.server_errors, collection.skipped_servers), (1, 1))

    def test_activity_calls_per_subscription_provider_and_vm_with_paging(self):
        events = [event(f"s{i}", SQL_SERVER, NOW - timedelta(days=1, minutes=i), "Microsoft.Sql/servers/firewallRules/write", "ops@example.com") for i in range(150)]
        events += [event("db1", SQL_DB, NOW - timedelta(days=2), "Microsoft.Sql/servers/databases/write", APP_ID)]
        events += [event("vm1", VM_SQL01, NOW - timedelta(days=3), "Microsoft.Compute/virtualMachines/restart/action", "ops@example.com")]
        events += [event("old", SQL_SERVER, NOW - timedelta(days=40), "Microsoft.Sql/servers/write", "ops@example.com")]
        fake = FakeAzure(events=events, page_size=100, activity_fail_subscriptions={SUB2})
        _, arm = clients(fake)
        start, end = NOW - timedelta(days=30), NOW
        # Ids are visited sorted; the second VM sorts after vm-sql-01 and hits the one-call bound.
        second_vm = "/subscriptions/sub-1/resourceGroups/data-rg/providers/Microsoft.Compute/virtualMachines/zz-sql-02"
        collection = collect_activity(arm, [SUB, SUB2], [VM_SQL01, second_vm], start=start, end=end, config=PostureConfig(max_vm_calls=1))
        self.assertEqual(sorted(collection.events_by_subscription), [SUB])
        self.assertEqual(collection.errors, {SUB2: "HTTP 429: throttled"})
        self.assertEqual(collection.skipped_vms, 1)
        kept = collection.events_by_subscription[SUB]
        self.assertEqual(len(kept), 102)  # 100 capped server events + db + vm; the fake does not filter dates
        self.assertEqual({item["resourceId"] for item in kept}, {SQL_SERVER.lower(), SQL_DB.lower(), VM_SQL01.lower()})
        activity_calls = [url for _, url in fake.calls if "eventtypes" in url]
        # sub-1: Microsoft.Sql (2 pages), Microsoft.SqlVirtualMachine, one VM; sub-2: the failing provider call.
        self.assertEqual(len(activity_calls), 5)
        filters = [parse_qs(urlparse(url).query)["$filter"][0] for url in activity_calls]
        self.assertIn("eventTimestamp ge '2026-08-17T10:00:00Z' and eventTimestamp le '2026-09-16T10:00:00Z' and resourceProvider eq 'Microsoft.Sql'", filters)
        self.assertIn(f"eventTimestamp ge '2026-08-17T10:00:00Z' and eventTimestamp le '2026-09-16T10:00:00Z' and resourceId eq '{VM_SQL01.lower()}'", filters)
        self.assertTrue(all("$select" in parse_qs(urlparse(url).query) for url in activity_calls))
        self.assertEqual(collection.calls, 5)

    def test_config_from_env_applies_bounds(self):
        config = PostureConfig.from_env({"FLUX_SQL_POSTURE_RETENTION_DAYS": "10", "FLUX_SQL_POSTURE_ACTIVITY_DAYS": "400", "FLUX_SQL_POSTURE_MAX_SERVERS": "x"})
        self.assertEqual((config.retention_days, config.activity_days, config.max_servers), (35, 90, 50))


class DatabaseCase(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "posture.duckdb")
        self.database.init()
        seed_database(self.database, today=TODAY)
        self.database.store_snapshot(
            "advisor-1",
            [],
            inventory_collected=False,
            advisor=[
                {"recommendationId": "sec-1", "resourceId": SQL_SERVER, "subscriptionId": SUB, "subscriptionName": "Production", "resourceType": "microsoft.sql/servers", "category": "Security", "impact": "High", "problem": "Auditing is not enabled", "solution": "Enable auditing", "savingsCurrency": "", "raw": {}},
                {"recommendationId": "ha-1", "resourceId": SQL_DB, "subscriptionId": SUB, "subscriptionName": "Production", "resourceType": "microsoft.sql/servers/databases", "category": "HighAvailability", "impact": "High", "problem": "No failover group", "solution": "Create one", "savingsCurrency": "", "raw": {}},
                {"recommendationId": "ops-1", "resourceId": VM_HCEDB, "subscriptionId": SUB, "subscriptionName": "Production", "resourceType": "microsoft.compute/virtualmachines", "category": "OperationalExcellence", "impact": "Low", "problem": "No backup", "solution": "Enable backup", "savingsCurrency": "", "raw": {}},
                {"recommendationId": "cost-web", "resourceId": "/subscriptions/sub-1/resourceGroups/data-rg/providers/Microsoft.Compute/virtualMachines/vm-web01", "subscriptionId": SUB, "subscriptionName": "Production", "resourceType": "microsoft.compute/virtualmachines", "category": "Cost", "impact": "Medium", "problem": "Underutilized", "solution": "Resize", "savingsAmount": 5.0, "savingsCurrency": "USD", "raw": {}},
            ],
            advisor_collected=True,
        )
        self.events = [
            event("fw1", SQL_SERVER, NOW - timedelta(days=1), "Microsoft.Sql/servers/firewallRules/write", "ops@example.com"),
            event("fw2", SQL_SERVER, NOW - timedelta(days=2), "Microsoft.Sql/servers/firewallRules/write", "ext.contractor@example.com"),
            event("db1", SQL_DB, NOW - timedelta(days=3), "Microsoft.Sql/servers/databases/write", APP_ID),
            event("vm1", VM_SQL01, NOW - timedelta(days=4), "Microsoft.Compute/virtualMachines/restart/action", "ops@example.com", status="Failed"),
        ]

    def tearDown(self):
        self.temp.cleanup()

    def run_job(self, fake, now=NOW):
        return run_sql_posture(
            self.database, credential=Credential(), subscription_ids=[SUB, SUB2], subscription_labels={SUB: "Production"},
            transport=fake, now=now, config=PostureConfig(), vm_ids=[VM_SQL01, VM_HCEDB],
        )


class JobAndReportTests(DatabaseCase):
    def test_extended_read_failure_is_named_in_the_message(self):
        """A degraded read makes the run partial, so it must say which read.

        flux-daily exits 2 and publishes no snapshot when this happens; before
        2026-09-19 the count was invisible and the message named only the
        bounds, so an operator could not tell a missing role from a 429.
        """
        # collect_extended lowercases server ids before the ARM reads.
        fake = FakeAzure(events=self.events, arm_failures=[(SQL_SERVER.lower(), "securityAlertPolicies")])
        outcome = self.run_job(fake)
        extended = outcome["sources"]["extended"]
        self.assertEqual(extended["status"], "partial")
        self.assertEqual(extended["errors"], 1)
        self.assertIn("1 read(s) failed", extended["message"])
        self.assertIn("securityAlertPolicies of", extended["message"])
        self.assertIn("AuthorizationFailed", extended["message"])
        self.assertEqual(outcome["status"], "partial")

    def test_no_tenant_scope_defender_pricings_read(self):
        """Microsoft.Security/pricings exists only under a subscription.

        The tenant-scope call this used to make 403'd for every caller ("or
        the scope is invalid"), nothing consumed its result, and the failure
        alone made every run partial (2026-09-19).
        """
        fake = FakeAzure(events=self.events)
        outcome = self.run_job(fake)
        self.assertEqual(outcome["sources"]["extended"]["errors"], 0)
        self.assertEqual(outcome["status"], "succeeded")
        self.assertNotIn(
            "microsoft.security/pricings",
            " ".join(url.lower() for _, url in fake.calls),
        )

    def test_run_stores_both_sources_and_the_report_reads_them(self):
        outcome = self.run_job(FakeAzure(events=self.events))
        self.assertEqual(outcome["status"], "succeeded")
        self.assertEqual(outcome["sources"]["servers"]["servers"], 2)
        self.assertEqual(outcome["sources"]["activity"]["events"], 4)

        report = build_report(self.database, today=TODAY, now=NOW)
        section = report["posture"]
        self.assertEqual(section["status"], "ok")
        self.assertEqual(section["collectedAt"], "2026-09-16T10:00:00+00:00")
        summary = section["summary"]
        self.assertEqual(
            {key: summary[key] for key in ("servers", "publicAccess", "noTlsMinimum", "sqlAuthEnabled", "externalAdmins", "allowAzureServices", "openInternet", "withPrivateEndpoint", "flagged")},
            {"servers": 2, "publicAccess": 1, "noTlsMinimum": 1, "sqlAuthEnabled": 1, "externalAdmins": 1, "allowAzureServices": 1, "openInternet": 1, "withPrivateEndpoint": 1, "flagged": 1},
        )
        self.assertEqual(summary["advisor"], {"total": 3, "byCategory": {"Security": 1, "HighAvailability": 1, "OperationalExcellence": 1}, "securityHigh": 1, "highAvailabilityHigh": 1})
        self.assertEqual(summary["activity"]["events"], 4)
        self.assertEqual(summary["activity"]["callers"], 3)
        self.assertEqual(summary["activity"]["windowStart"], "2026-08-17T10:00:00+00:00")
        servers = {item["name"]: item for item in section["servers"]}
        self.assertEqual(servers["sqlsrv-prod"]["subscriptionName"], "Production")
        self.assertIn("SQL authentication still enabled", servers["sqlsrv-prod"]["flagLabels"])
        self.assertEqual(servers["sqlsrv-prod"]["entraAdmin"]["login"], "ext.contractor@example.com")
        self.assertEqual(servers["sqlsrv-prod"]["collectedAt"], "2026-09-16T10:00:00+00:00")
        self.assertEqual(list(section["advisor"]), ["Security", "HighAvailability", "OperationalExcellence"])
        self.assertEqual(section["advisor"]["Security"][0]["problem"], "Auditing is not enabled")
        activity = section["activity"]
        self.assertEqual([item["eventId"] for item in activity["events"]], ["fw1", "fw2", "db1", "vm1"])
        self.assertEqual(activity["events"][0]["timestamp"], "2026-09-15T10:00:00+00:00")
        self.assertEqual(activity["operations"][0], {"operation": "Microsoft.Sql/servers/firewallRules/write", "count": 2})
        self.assertEqual(activity["byStatus"], {"Failed": 1, "Succeeded": 3})
        self.assertFalse(any("posture" in line.lower() for line in report["limitations"]))
        # The SQL Advisor rows stay out of the default Opportunities view.
        self.assertEqual(self.database.opportunities(source="azure_advisor")["total"], 1)

        # Workbook: the Posture sheet carries the summary and the server rows.
        book = load_workbook(BytesIO(build_sql_workload_workbook(report)))
        self.assertEqual(book.sheetnames, list(SHEETS))
        sheet = book["Posture"]
        labels = {row[0].value: row[1].value for row in sheet.iter_rows() if row[0].value}
        self.assertEqual(labels["Azure SQL servers with posture"], 2)
        self.assertEqual(labels["  SQL authentication still enabled"], 1)
        self.assertEqual(labels["  Security, high impact"], 1)
        self.assertEqual(labels["Activity events, last 30 days"], 4)
        cells = [cell.value for row in sheet.iter_rows() for cell in row if cell.value]
        self.assertIn("sqlsrv-locked", cells)
        self.assertIn("Auditing is not enabled", cells)
        self.assertIn("Microsoft.Sql/servers/firewallRules/write", cells)
        self.assertIn("corr-fw1", cells)

    def test_failed_collection_keeps_the_last_good_data_and_says_so(self):
        self.run_job(FakeAzure(events=self.events))
        later = NOW + timedelta(days=1)
        outcome = self.run_job(FakeAzure(arg_fail=True, activity_fail_subscriptions={SUB, SUB2}), now=later)
        self.assertEqual(outcome["status"], "failed")
        report = build_report(self.database, today=later.date(), now=later)
        section = report["posture"]
        self.assertEqual(section["status"], "ok")
        self.assertEqual(section["collectedAt"], "2026-09-16T10:00:00+00:00")
        self.assertEqual(section["summary"]["servers"], 2)
        self.assertEqual(section["summary"]["activity"]["events"], 4)
        self.assertEqual(section["sources"]["servers"]["status"], "failed")
        posture_lines = [line for line in report["limitations"] if line.startswith("SQL posture")]
        self.assertEqual(len(posture_lines), 2)
        self.assertIn("Resource Graph server query failed", posture_lines[0])
        self.assertIn("Activity log collection failed", posture_lines[1])

    def test_partial_activity_keeps_the_failed_subscription_rows(self):
        self.run_job(FakeAzure(events=self.events))
        second = FakeAzure(events=self.events[:1], activity_fail_subscriptions={SUB})
        outcome = self.run_job(second, now=NOW + timedelta(hours=1))
        self.assertEqual(outcome["sources"]["activity"]["status"], "partial")
        _, events = store.load_activity_events(self.database, start=NOW - timedelta(days=30), end=NOW + timedelta(hours=1))
        self.assertEqual(len(events), 4)  # sub-1 failed, so its earlier rows stay

    def test_activity_retention_prunes_old_rows_and_replaces_the_window(self):
        self.run_job(FakeAzure(events=self.events))
        with self.database.writer_lease(), self.database.connect() as db:
            db.execute(
                "INSERT INTO sql_activity_events VALUES (?, ?, 'ancient', ?, 'Microsoft.Sql/servers/write', 'Succeeded', 'ops@example.com', 'c', 'Administrative', 'Informational', ?, '{}')",
                [SUB, SQL_SERVER.lower(), NOW - timedelta(days=36), NOW],
            )
        later = NOW + timedelta(days=1)
        self.run_job(FakeAzure(events=self.events[:2]), now=later)
        with self.database.connect(read_only=True) as db:
            ids = sorted(row[0] for row in db.execute("SELECT event_id FROM sql_activity_events").fetchall())
            runs = db.execute("SELECT source, status FROM sql_posture_source_runs ORDER BY collected_at, source").fetchall()
        self.assertEqual(ids, ["fw1", "fw2"])
        self.assertEqual(runs, [("activity", "succeeded"), ("extended", "succeeded"), ("servers", "succeeded"), ("activity", "succeeded"), ("extended", "succeeded"), ("servers", "succeeded")])

    def test_not_collected_report_has_a_limitation_and_empty_section(self):
        report = build_report(self.database, today=TODAY, now=NOW)
        section = report["posture"]
        self.assertEqual(section["status"], "not_collected")
        self.assertEqual(section["summary"]["servers"], 0)
        self.assertEqual(section["summary"]["advisor"]["total"], 3)
        self.assertIn(posture.NOT_COLLECTED_LIMITATION, report["limitations"])

    def test_inventory_server_without_posture_row_is_reported(self):
        fake = FakeAzure(events=self.events)
        del fake.servers[SQL_SERVER]
        self.run_job(fake)
        report = build_report(self.database, today=TODAY, now=NOW)
        self.assertTrue(any("have no posture row" in line for line in report["limitations"]))


class RouteTests(DatabaseCase):
    def test_reader_gets_the_posture_section(self):
        from api.main import app, limiter

        try:
            limiter.reset()
        except Exception:  # noqa: BLE001
            pass
        original = app.state.auth
        app.state.auth = AuthService(
            Settings(auth_mode="entra", trust_easyauth_headers=True, entra_tenant_id="tenant-1", entra_admin_assignments=("flux.admin",), entra_reader_assignments=("flux.reader",))
        )
        claims = {"claims": [{"typ": "roles", "val": "flux.reader"}, {"typ": "tid", "val": "tenant-1"}]}
        headers = {"x-ms-client-principal": base64.b64encode(json.dumps(claims).encode()).decode()}
        try:
            self.run_job(FakeAzure(events=self.events))
            with patch("api.main.database", self.database):
                response = TestClient(app, raise_server_exceptions=False).get("/api/reports/sql-workloads", headers=headers)
            self.assertEqual(response.status_code, 200, response.text[:300])
            section = response.json()["posture"]
            self.assertEqual(section["summary"]["servers"], 2)
            self.assertEqual(section["summary"]["externalAdmins"], 1)
            self.assertEqual(section["summary"]["advisor"]["securityHigh"], 1)
        finally:
            app.state.auth = original


if __name__ == "__main__":
    unittest.main()
