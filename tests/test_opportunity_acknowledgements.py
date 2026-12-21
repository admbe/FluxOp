"""Opportunity acknowledgements: planned, accepted risk, snoozed, plan link.

Covers the state transitions, snooze expiry against a fixed clock, the
hidden-by-default Opportunities view, re-attachment when the listed id for an
action changes, linking a VM opportunity to the current right-sizing plan,
the export columns, the Ask Flux tool filter, and admin-only writes (the gate
cost anomaly review_status uses). Identifiers and names are synthetic.
"""

from __future__ import annotations

import base64
import csv
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from api import opportunity_acknowledgements as acks
from api.auth import AuthService
from api.config import Settings
from api.database import FluxDatabase
from api.intelligence_assistant import TOOL_DEFINITIONS, GovernedToolExecutor, _bounded
from api.main import app, limiter


SUBSCRIPTION = "00000000-0000-4000-8000-000000000031"
GROUP = f"/subscriptions/{SUBSCRIPTION}/resourcegroups/rg-ack"
VM_ID = f"{GROUP}/providers/microsoft.compute/virtualmachines/vm-ack-1"
DISK_ID = f"{GROUP}/providers/microsoft.compute/disks/disk-ack-1"
VM_OPPORTUNITY = f"flux:stopped_allocated_vm:{VM_ID}"
DISK_OPPORTUNITY = f"flux:unattached_disk:{DISK_ID}"
T0 = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)


def _resource(resource_id: str, name: str, resource_type: str) -> dict:
    return {
        "resourceId": resource_id,
        "name": name,
        "resourceType": resource_type,
        "subscriptionId": SUBSCRIPTION,
        "subscriptionName": "Synthetic",
        "resourceGroup": "rg-ack",
        "region": "westus3",
        "tags": {},
    }


def _finding(rule_id: str, resource_id: str, resource_type: str, title: str) -> dict:
    return {
        "findingId": f"{rule_id}:{resource_id}",
        "ruleId": rule_id,
        "source": "flux_intelligence",
        "resourceId": resource_id,
        "relatedResourceId": "",
        "subscriptionId": SUBSCRIPTION,
        "subscriptionName": "Synthetic",
        "resourceType": resource_type,
        "resourceGroup": "rg-ack",
        "region": "westus3",
        "category": "Cost",
        "impact": "Medium",
        "confidence": "High",
        "title": title,
        "reason": "Synthetic finding.",
        "evidence": {},
        "estimatedMonthlySavings": None,
        "savingsCurrency": "",
        "ruleVersion": "test",
    }


def seed(database: FluxDatabase) -> None:
    database.store_snapshot(
        "ack-snapshot",
        [
            _resource(VM_ID, "vm-ack-1", acks.VM_RESOURCE_TYPE),
            _resource(DISK_ID, "disk-ack-1", "microsoft.compute/disks"),
        ],
        advisor=[],
        advisor_collected=True,
        intelligence=[
            _finding(
                "stopped_allocated_vm", VM_ID, acks.VM_RESOURCE_TYPE,
                "vm-ack-1: Stopped but still allocated",
            ),
            _finding(
                "unattached_disk", DISK_ID, "microsoft.compute/disks",
                "disk-ack-1: Unattached managed disk",
            ),
        ],
        intelligence_collected=True,
    )
    database.refresh_current_views()


def ids(listing: dict) -> list[str]:
    return sorted(item["id"] for item in listing["items"])


def by_id(listing: dict) -> dict[str, dict]:
    return {item["id"]: item for item in listing["items"]}


class StateTransitionTests(unittest.TestCase):
    def change(self, previous, now=T0, **request):
        values = {
            "status": None, "snooze_days": None, "note": None,
            "plan_action": "keep", "board_id": "",
        }
        values.update(request)
        return acks.next_state(previous, now=now, **values)

    def test_status_note_and_plan_changes(self):
        planned, changes = self.change(None, status="planned")
        self.assertEqual((planned["status"], changes), ("planned", ["status"]))
        self.assertEqual(self.change(planned, status="planned")[1], [])
        self.assertEqual(self.change(None, status="none")[1], [])

        risk, changes = self.change(planned, status="accepted_risk", note="Owner accepts the cost")
        self.assertEqual(risk["status"], "accepted_risk")
        self.assertEqual(changes, ["status", "note"])

        linked, changes = self.change(risk, plan_action="associate", board_id="board-1")
        self.assertEqual(changes, ["plan"])
        self.assertEqual(
            (linked["status"], linked["note"], linked["planBoardId"]),
            ("accepted_risk", "Owner accepts the cost", "board-1"),
        )

        cleared, changes = self.change(linked, status="none", plan_action="remove")
        self.assertEqual(changes, ["status", "plan"])
        self.assertEqual(
            (cleared["status"], cleared["planBoardId"], cleared["note"]),
            ("none", "", "Owner accepts the cost"),
        )

    def test_snooze_restarts_and_a_plan_link_keeps_it(self):
        snoozed, _ = self.change(None, status="snoozed", snooze_days=30)
        self.assertEqual(snoozed["snoozeUntil"], T0 + timedelta(days=30))

        later = T0 + timedelta(days=10)
        linked, changes = self.change(snoozed, now=later, plan_action="associate", board_id="board-1")
        self.assertEqual(changes, ["plan"])
        self.assertEqual(linked["snoozeUntil"], T0 + timedelta(days=30))

        extended, changes = self.change(linked, now=later, status="snoozed", snooze_days=60)
        self.assertEqual(changes, ["status"])
        self.assertEqual(
            (extended["snoozeDays"], extended["snoozeUntil"]),
            (60, later + timedelta(days=60)),
        )

    def test_snooze_expires_at_its_end(self):
        end = T0 + timedelta(days=30)
        record = {"status": "snoozed", "snoozeDays": 30, "snoozeUntil": end, "planBoardId": ""}
        just_before = end - timedelta(seconds=1)
        self.assertEqual(acks.effective_status(record, just_before), "snoozed")
        self.assertTrue(acks.is_hidden(record, just_before))

        self.assertEqual(acks.effective_status(record, end), "none")
        self.assertTrue(acks.snooze_expired(record, end))
        self.assertFalse(acks.is_hidden(record, end))
        # A plan link still hides it after the snooze ends.
        self.assertTrue(acks.is_hidden({**record, "planBoardId": "board-1"}, end))


class IdentityResolutionTests(unittest.TestCase):
    RECORD = {
        "opportunityId": DISK_OPPORTUNITY,
        "status": "planned",
        "resourceId": DISK_ID,
        "family": "unattached_disk",
        "planBoardId": "",
        "updatedAt": T0,
    }

    def test_record_follows_its_action_to_a_new_listed_id(self):
        # Advisor now corroborates the disk, so the listed id is Advisor's.
        current = [
            ("advisor:rec-1", DISK_ID.upper(), "unattached_disk"),
            (VM_OPPORTUNITY, VM_ID, "compute_shutdown"),
        ]
        resolved = acks.resolve_acknowledgements(current, [self.RECORD])
        self.assertEqual(list(resolved), ["advisor:rec-1"])
        self.assertEqual(resolved["advisor:rec-1"]["matchedBy"], "resource_family")

    def test_ambiguous_or_owned_targets_are_left_alone(self):
        shared = [
            ("advisor:rec-1", DISK_ID, "unattached_disk"),
            ("advisor:rec-2", DISK_ID, "unattached_disk"),
        ]
        self.assertEqual(acks.resolve_acknowledgements(shared, [self.RECORD]), {})

        own = {**self.RECORD, "opportunityId": "advisor:rec-1", "status": "accepted_risk"}
        resolved = acks.resolve_acknowledgements(shared[:1], [self.RECORD, own])
        self.assertEqual(
            (resolved["advisor:rec-1"]["status"], resolved["advisor:rec-1"]["matchedBy"]),
            ("accepted_risk", "id"),
        )


class AcknowledgementStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "acknowledgements.duckdb")
        self.database.init()
        seed(self.database)
        self.now = T0
        clock = patch.object(acks, "utc_now", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def tearDown(self):
        self.temp.cleanup()

    def listing(self, view: str = "all") -> dict:
        return self.database.opportunities(include_governance=True, acknowledgement=view)

    def advance(self, **delta) -> None:
        self.now = self.now + timedelta(**delta)

    def test_transitions_keep_the_note_and_record_history(self):
        db = self.database
        first = db.set_opportunity_acknowledgement(
            DISK_OPPORTUNITY, status="planned", note="Q4 clean-up", updated_by="ada@example.test",
        )
        self.assertTrue(first["changed"])
        self.assertEqual(first["acknowledgement"]["status"], "planned")
        self.assertEqual(first["acknowledgement"]["updatedBy"], "ada@example.test")
        self.assertTrue(first["acknowledgement"]["hidden"])

        self.advance(minutes=1)
        repeat = db.set_opportunity_acknowledgement(
            DISK_OPPORTUNITY, status="planned", updated_by="ada@example.test",
        )
        self.assertFalse(repeat["changed"])
        self.advance(minutes=1)
        db.set_opportunity_acknowledgement(
            DISK_OPPORTUNITY, status="accepted_risk", updated_by="bo@example.test",
        )
        self.advance(minutes=1)
        db.set_opportunity_acknowledgement(
            DISK_OPPORTUNITY, status="none", updated_by="bo@example.test",
        )

        detail = db.opportunity_acknowledgement_detail(DISK_OPPORTUNITY)
        current = detail["acknowledgement"]
        self.assertEqual(
            (current["status"], current["note"], current["updatedBy"]),
            ("none", "Q4 clean-up", "bo@example.test"),
        )
        self.assertEqual(current["updatedAt"], (T0 + timedelta(minutes=3)).isoformat())
        self.assertEqual(
            [entry["status"] for entry in detail["history"]],
            ["none", "accepted_risk", "planned"],
        )
        self.assertEqual(detail["history"][-1]["changes"], ["status", "note"])

    def test_unknown_opportunity_and_snooze_without_days_are_refused(self):
        with self.assertRaises(acks.OpportunityNotFound):
            self.database.set_opportunity_acknowledgement(
                "flux:unattached_disk:/subscriptions/gone", status="planned",
            )
        with self.assertRaises(ValueError):
            self.database.set_opportunity_acknowledgement(DISK_OPPORTUNITY, status="snoozed")

    def test_acknowledged_items_are_hidden_from_the_open_view_only(self):
        self.database.set_opportunity_acknowledgement(
            DISK_OPPORTUNITY, status="accepted_risk", updated_by="ada",
        )
        open_view = self.listing("open")
        self.assertEqual(ids(open_view), [VM_OPPORTUNITY])
        self.assertEqual(open_view["total"], 1)
        counts = open_view["acknowledgements"]["counts"]
        self.assertEqual(
            (counts["open"], counts["acknowledged"], counts["acceptedRisk"], counts["planned"]),
            (1, 1, 1, 0),
        )
        self.assertEqual(ids(self.listing("accepted_risk")), [DISK_OPPORTUNITY])
        self.assertEqual(ids(self.listing("acknowledged")), [DISK_OPPORTUNITY])
        self.assertEqual(ids(self.listing("planned")), [])

        everything = self.listing("all")
        self.assertEqual(ids(everything), sorted([DISK_OPPORTUNITY, VM_OPPORTUNITY]))
        self.assertEqual(
            by_id(everything)[DISK_OPPORTUNITY]["acknowledgement"]["status"], "accepted_risk",
        )
        self.assertIsNone(by_id(everything)[VM_OPPORTUNITY]["acknowledgement"])

    def test_snooze_returns_to_the_open_view_when_it_ends(self):
        self.database.set_opportunity_acknowledgement(
            DISK_OPPORTUNITY, status="snoozed", snooze_days=30, updated_by="ada",
        )
        self.assertEqual(ids(self.listing("open")), [VM_OPPORTUNITY])
        self.assertEqual(ids(self.listing("snoozed")), [DISK_OPPORTUNITY])

        self.advance(days=29, hours=23)
        self.assertEqual(ids(self.listing("open")), [VM_OPPORTUNITY])

        self.advance(hours=1)
        open_view = self.listing("open")
        self.assertEqual(ids(open_view), sorted([DISK_OPPORTUNITY, VM_OPPORTUNITY]))
        returned = by_id(open_view)[DISK_OPPORTUNITY]["acknowledgement"]
        self.assertEqual(
            (returned["status"], returned["snoozeExpired"], returned["hidden"]),
            ("none", True, False),
        )
        self.assertEqual(open_view["acknowledgements"]["counts"]["expiredSnoozes"], 1)
        self.assertEqual(ids(self.listing("snoozed")), [])

        history = self.database.opportunity_acknowledgement_detail(DISK_OPPORTUNITY)["history"]
        self.assertEqual(
            [(entry["status"], entry["snoozeDays"]) for entry in history], [("snoozed", 30)],
        )

    def seed_valuation(self) -> None:
        """One governed valuation row per finding, so the Overview's valued
        tiles have something to count (synthetic amounts)."""
        with self.database.connect() as db:
            for resource_id, family, gross in (
                (VM_ID, "stopped_allocated_vm", 120.0),
                (DISK_ID, "unattached_disk", 30.0),
            ):
                db.execute(
                    """
                    INSERT INTO opportunity_valuation_snapshots_v2 (
                        snapshot_id, computed_at, resource_id, opportunity_type,
                        source, valuation_status, monthly_gross,
                        monthly_risk_adjusted, currency, value_source,
                        valuation_basis, cost_snapshot_id, cost_type,
                        cost_period_start, cost_period_end, confidence,
                        method_version
                    ) VALUES (
                        'ack-snapshot', ?, ?, ?, 'flux_intelligence', 'valued',
                        ?, ?, 'USD', 'test', 'test', 'ack-snapshot',
                        'ActualCost', NULL, NULL, 0.8, 'test'
                    )
                    """,
                    [T0, resource_id.lower(), family, gross, gross * 0.8],
                )
            db.commit()
        self.database.refresh_current_views()

    def test_overview_counts_follow_the_open_view(self):
        # Since acknowledged items left the default Opportunities view, the
        # Overview's signal counts kept counting them, so a click from a
        # signal landed on fewer rows than the count showed.
        self.seed_valuation()

        def kinds(overview: dict) -> dict[str, dict]:
            return {row["name"]: row for row in overview["opportunitiesByKind"]}

        before = self.database.overview()
        disk = kinds(before)["flux_unattached_disk"]
        self.assertEqual(
            (disk["count"], disk["acknowledged"], disk["value"]), (1, 0, 30.0)
        )
        self.assertEqual(before["summary"]["opportunityCount"], 2)
        self.assertEqual(before["summary"]["acknowledgedOpportunityCount"], 0)

        self.database.set_opportunity_acknowledgement(
            DISK_OPPORTUNITY, status="snoozed", snooze_days=30, updated_by="ada",
        )
        after = self.database.overview()
        disk = kinds(after)["flux_unattached_disk"]
        self.assertEqual(
            (disk["count"], disk["acknowledged"], disk["value"]), (0, 1, 0.0)
        )
        self.assertEqual(kinds(after)["flux_stopped_allocated_vm"]["count"], 1)
        self.assertEqual(after["summary"]["opportunityCount"], 1)
        self.assertEqual(after["summary"]["acknowledgedOpportunityCount"], 1)
        self.assertEqual(after["summary"]["monthlyGrossSavings"], 120.0)
        # The signal's deep link lands on exactly the rows it counted.
        self.assertEqual(
            self.database.opportunities(
                kind="flux_unattached_disk", include_governance=True, acknowledgement="open",
            )["total"],
            0,
        )

        # When the snooze ends the finding is open again on both pages.
        self.advance(days=30)
        again = self.database.overview()
        self.assertEqual(kinds(again)["flux_unattached_disk"]["count"], 1)
        self.assertEqual(again["summary"]["opportunityCount"], 2)
        self.assertEqual(again["summary"]["acknowledgedOpportunityCount"], 0)

    def test_bulk_update_reports_ids_that_no_longer_exist(self):
        gone = "flux:unattached_disk:/subscriptions/gone"
        result = self.database.set_opportunity_acknowledgements(
            [VM_OPPORTUNITY, DISK_OPPORTUNITY, gone], status="planned", updated_by="ada",
        )
        self.assertEqual(result["updated"], 2)
        self.assertEqual(result["missing"], [gone])
        self.assertEqual(ids(self.listing("planned")), sorted([DISK_OPPORTUNITY, VM_OPPORTUNITY]))

    def test_vm_opportunity_links_to_the_current_plan_in_one_call(self):
        db = self.database
        primary = next(board for board in db.rightsizing_boards() if board["isPrimary"])
        bucket = db.save_rightsizing_bucket(
            {"region": "westus3", "sku": "Standard_D4s_v5", "strategy": "Reservation 1y"},
            updated_by="planner",
        )
        db.assign_rightsizing_vms(
            [{"vmKey": VM_ID, "vmName": "vm-ack-1", "bucketKey": bucket["bucketKey"]}],
            actor="planner",
        )

        before = by_id(self.listing("open"))
        self.assertIsNone(before[VM_OPPORTUNITY]["acknowledgement"])
        self.assertEqual(before[VM_OPPORTUNITY]["planPlacement"]["label"], "westus3 · Standard_D4s_v5")
        self.assertIsNone(before[DISK_OPPORTUNITY]["planPlacement"])

        linked = db.set_opportunity_acknowledgement(
            VM_OPPORTUNITY, plan_action="associate", updated_by="ada",
        )
        self.assertEqual(linked["acknowledgement"]["planBoardId"], primary["id"])
        self.assertEqual(linked["acknowledgement"]["planBoardName"], primary["name"])
        self.assertEqual(linked["acknowledgement"]["status"], "none")
        self.assertEqual(linked["planPlacement"]["bucketKey"], bucket["bucketKey"])
        self.assertEqual(linked["currentPlan"]["boardId"], primary["id"])
        self.assertEqual(ids(self.listing("in_plan")), [VM_OPPORTUNITY])
        self.assertEqual(ids(self.listing("open")), [DISK_OPPORTUNITY])

        self.advance(minutes=1)
        db.set_opportunity_acknowledgement(VM_OPPORTUNITY, plan_action="remove", updated_by="ada")
        self.assertEqual(ids(self.listing("in_plan")), [])
        with self.assertRaises(acks.PlanBoardNotFound):
            db.set_opportunity_acknowledgement(
                VM_OPPORTUNITY, plan_action="associate", board_id="no-such-board",
            )

    def test_acknowledgement_survives_the_ask_flux_output_bound(self):
        self.database.set_opportunity_acknowledgement(
            DISK_OPPORTUNITY, status="planned", note="Q4", updated_by="ada",
        )
        item = by_id(self.listing("all"))[DISK_OPPORTUNITY]
        self.assertEqual(_bounded(item)["acknowledgement"]["note"], "Q4")


def _reset_limiter() -> None:
    try:
        limiter.reset()
    except Exception:
        pass


class _ApiTestCase(unittest.TestCase):
    def setUp(self):
        _reset_limiter()
        self.client = TestClient(app, raise_server_exceptions=False)
        self.original_auth = app.state.auth
        app.state.auth = AuthService(Settings(auth_mode="mock", allow_mock_auth=True))

    def tearDown(self):
        _reset_limiter()
        app.state.auth = self.original_auth


class ListAndExportApiTests(_ApiTestCase):
    def test_list_and_export_default_to_the_open_view(self):
        with patch("api.main.database") as database:
            database.opportunities.return_value = {"items": [], "total": 0}
            self.assertEqual(self.client.get("/api/opportunities").status_code, 200)
            self.assertEqual(database.opportunities.call_args.kwargs["acknowledgement"], "open")
            response = self.client.get("/api/opportunities?acknowledgement=snoozed")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(database.opportunities.call_args.kwargs["acknowledgement"], "snoozed")
            self.assertEqual(self.client.get("/api/opportunities?acknowledgement=bogus").status_code, 422)
            self.assertEqual(self.client.get("/api/opportunities/export").status_code, 200)
            self.assertEqual(database.opportunities.call_args.kwargs["acknowledgement"], "open")

    def test_exports_carry_status_note_snooze_end_and_plan(self):
        with TemporaryDirectory() as temp:
            database = FluxDatabase(Path(temp) / "export.duckdb")
            database.init()
            seed(database)
            with patch.object(acks, "utc_now", return_value=T0):
                database.set_opportunity_acknowledgement(
                    DISK_OPPORTUNITY, status="snoozed", snooze_days=60,
                    note="Waiting on the owner", updated_by="ada@example.test",
                )
                database.set_opportunity_acknowledgement(
                    VM_OPPORTUNITY, status="planned", plan_action="associate",
                    updated_by="ada@example.test",
                )
                result = database.opportunities(include_governance=True, acknowledgement="all")

        with patch("api.main.database") as mock_database:
            mock_database.opportunities.return_value = result
            csv_response = self.client.get("/api/opportunities/export?format=csv&acknowledgement=all")
            xlsx_response = self.client.get("/api/opportunities/export?format=xlsx&acknowledgement=all")

        self.assertEqual(csv_response.status_code, 200, csv_response.text[:300])
        rows = {row["resourceId"]: row for row in csv.DictReader(StringIO(csv_response.text))}
        for field in acks.EXPORT_FIELDS:
            self.assertIn(field, rows[DISK_ID])
        disk = rows[DISK_ID]
        self.assertEqual(disk["acknowledgementStatus"], "snoozed")
        self.assertEqual(disk["acknowledgementNote"], "Waiting on the owner")
        self.assertEqual(disk["snoozeUntil"], (T0 + timedelta(days=60)).isoformat())
        self.assertEqual(disk["acknowledgedBy"], "ada@example.test")
        self.assertEqual(disk["planBoardId"], "")
        vm = rows[VM_ID]
        self.assertEqual(vm["acknowledgementStatus"], "planned")
        self.assertEqual(vm["planBoardName"], "Default")
        self.assertTrue(vm["planBoardId"])
        self.assertEqual(vm["snoozeUntil"], "")

        self.assertEqual(xlsx_response.status_code, 200)
        sheet = load_workbook(BytesIO(xlsx_response.content))["Data"]
        header = [cell.value for cell in sheet[1]]
        for field in acks.EXPORT_FIELDS:
            self.assertIn(field, header)
        statuses = {
            row[header.index("resourceId")]: row[header.index("acknowledgementStatus")]
            for row in sheet.iter_rows(min_row=2, values_only=True)
        }
        self.assertEqual(statuses, {DISK_ID: "snoozed", VM_ID: "planned"})


def _principal(role: str, email: str) -> dict[str, str]:
    claims = [
        {"typ": "roles", "val": role},
        {"typ": "tid", "val": "tenant-1"},
        {"typ": "preferred_username", "val": email},
    ]
    encoded = base64.b64encode(json.dumps({"claims": claims}).encode()).decode()
    return {"x-ms-client-principal": encoded}


class AuthorizationTests(_ApiTestCase):
    """Writes need Flux.Admin, the dependency cost anomaly review_status uses."""

    BODY = {"opportunityId": DISK_OPPORTUNITY, "status": "planned", "note": "Q4"}

    def setUp(self):
        super().setUp()
        app.state.auth = AuthService(
            Settings(
                auth_mode="entra",
                trust_easyauth_headers=True,
                entra_tenant_id="tenant-1",
                entra_admin_assignments=("flux.admin",),
                entra_reader_assignments=("flux.reader",),
            )
        )

    def test_reader_can_read_but_not_write(self):
        reader = _principal("flux.reader", "reader@example.test")
        with patch("api.main.database") as database:
            database.opportunity_acknowledgement_detail.return_value = {
                "opportunityId": DISK_OPPORTUNITY, "history": [],
            }
            read = self.client.get(
                "/api/opportunities/acknowledgement",
                params={"opportunityId": DISK_OPPORTUNITY},
                headers=reader,
            )
            write = self.client.put("/api/opportunities/acknowledgement", json=self.BODY, headers=reader)
            bulk = self.client.put(
                "/api/opportunities/acknowledgements",
                json={"opportunityIds": [DISK_OPPORTUNITY], "status": "planned"},
                headers=reader,
            )
            review = self.client.put(
                "/api/cost/anomalies/review",
                json={
                    "runId": "run-1", "costType": "ActualCost", "scopeType": "resource",
                    "scopeId": DISK_ID, "reviewStatus": "acknowledged",
                },
                headers=reader,
            )
        self.assertEqual(read.status_code, 200, read.text[:300])
        for response in (write, bulk, review):
            self.assertEqual(response.status_code, 403, response.text[:300])
            self.assertIn("Flux.Admin", response.json()["detail"])
        database.set_opportunity_acknowledgement.assert_not_called()
        database.set_opportunity_acknowledgements.assert_not_called()

    def test_anonymous_write_is_refused(self):
        response = self.client.put("/api/opportunities/acknowledgement", json=self.BODY)
        self.assertEqual(response.status_code, 401)

    def test_admin_write_is_attributed_to_the_caller(self):
        admin = _principal("flux.admin", "admin@example.test")
        with patch("api.main.database") as database:
            database.set_opportunity_acknowledgement.return_value = {
                "opportunityId": DISK_OPPORTUNITY, "changed": True,
            }
            database.set_opportunity_acknowledgements.return_value = {
                "items": [], "missing": [], "updated": 0, "currentPlan": None,
            }
            single = self.client.put(
                "/api/opportunities/acknowledgement",
                json={**self.BODY, "status": "snoozed", "snoozeDays": 30, "planAction": "associate"},
                headers=admin,
            )
            bulk = self.client.put(
                "/api/opportunities/acknowledgements",
                json={"opportunityIds": [DISK_OPPORTUNITY, VM_OPPORTUNITY], "planAction": "associate"},
                headers=admin,
            )
        self.assertEqual(single.status_code, 200, single.text[:300])
        args, kwargs = database.set_opportunity_acknowledgement.call_args
        self.assertEqual(args, (DISK_OPPORTUNITY,))
        self.assertEqual(kwargs["updated_by"], "admin@example.test")
        self.assertEqual(
            (kwargs["status"], kwargs["snooze_days"], kwargs["plan_action"], kwargs["note"]),
            ("snoozed", 30, "associate", "Q4"),
        )
        self.assertEqual(bulk.status_code, 200, bulk.text[:300])
        args, kwargs = database.set_opportunity_acknowledgements.call_args
        self.assertEqual(args, ([DISK_OPPORTUNITY, VM_OPPORTUNITY],))
        self.assertEqual((kwargs["status"], kwargs["note"]), (None, None))

    def test_admin_errors_map_to_404_and_422(self):
        admin = _principal("flux.admin", "admin@example.test")
        with patch("api.main.database") as database:
            database.set_opportunity_acknowledgement.side_effect = acks.OpportunityNotFound("gone")
            missing = self.client.put("/api/opportunities/acknowledgement", json=self.BODY, headers=admin)
            database.set_opportunity_acknowledgement.side_effect = ValueError("Snoozing needs snoozeDays.")
            invalid = self.client.put("/api/opportunities/acknowledgement", json=self.BODY, headers=admin)
            unknown = self.client.put(
                "/api/opportunities/acknowledgement",
                json={**self.BODY, "status": "ignored"},
                headers=admin,
            )
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(unknown.status_code, 422)


class AskFluxToolTests(unittest.TestCase):
    def test_search_opportunities_defaults_to_the_open_view(self):
        definition = next(
            tool for tool in TOOL_DEFINITIONS
            if tool["function"]["name"] == "search_opportunities"
        )
        self.assertEqual(
            definition["function"]["parameters"]["properties"]["acknowledgement"]["enum"],
            list(acks.FILTERS),
        )
        database = MagicMock()
        database.opportunities.return_value = {"items": [], "total": 0}
        tools = GovernedToolExecutor(
            database, Settings(intelligence_ai_tool_cache_seconds=0), docs=MagicMock(),
        )
        for arguments, expected in (
            ({}, "open"),
            ({"acknowledgement": "planned"}, "planned"),
            ({"acknowledgement": "all"}, "all"),
            ({"acknowledgement": "nonsense"}, "open"),
        ):
            tools.execute("search_opportunities", arguments)
            self.assertEqual(database.opportunities.call_args.kwargs["acknowledgement"], expected)


def seed_disks(database: FluxDatabase, names: list[str]) -> dict[str, str]:
    """Unattached-disk findings worth 20 a month each; name -> opportunity id."""
    resources, findings, opportunity_ids = [], [], {}
    for name in names:
        resource_id = f"{GROUP}/providers/microsoft.compute/disks/{name}"
        resources.append(_resource(resource_id, name, "microsoft.compute/disks"))
        finding = _finding(
            "unattached_disk", resource_id, "microsoft.compute/disks",
            f"{name}: Unattached managed disk",
        )
        finding.update(estimatedMonthlySavings=20.0, savingsCurrency="USD")
        findings.append(finding)
        opportunity_ids[name] = f"flux:unattached_disk:{resource_id}"
    database.store_snapshot(
        "remediation-snapshot",
        resources,
        advisor=[],
        advisor_collected=True,
        intelligence=findings,
        intelligence_collected=True,
    )
    database.refresh_current_views()
    return opportunity_ids


class RemediationPackageTests(unittest.TestCase):
    """Accepted-risk and snoozed opportunities stay out of the ServiceNow package."""

    NAMES = ["disk-open", "disk-planned", "disk-risk", "disk-snoozed", "disk-snooze-ended", "disk-in-plan"]
    PACKAGED = ["disk-in-plan", "disk-open", "disk-planned", "disk-snooze-ended"]

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "remediation.duckdb")
        self.database.init()
        self.ids = seed_disks(self.database, self.NAMES)
        self.now = T0
        clock = patch.object(acks, "utc_now", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def tearDown(self):
        self.temp.cleanup()

    def test_accepted_risk_and_active_snoozes_are_left_out_and_counted(self):
        db = self.database
        db.set_opportunity_acknowledgement(
            self.ids["disk-snooze-ended"], status="snoozed", snooze_days=30, updated_by="ada",
        )
        self.now = T0 + timedelta(days=31)
        db.set_opportunity_acknowledgement(self.ids["disk-planned"], status="planned", updated_by="ada")
        db.set_opportunity_acknowledgement(
            self.ids["disk-risk"], status="accepted_risk", note="Retention hold", updated_by="ada",
        )
        db.set_opportunity_acknowledgement(
            self.ids["disk-snoozed"], status="snoozed", snooze_days=60, updated_by="ada",
        )
        db.set_opportunity_acknowledgement(self.ids["disk-in-plan"], plan_action="associate", updated_by="ada")

        package = db.remediation_package(minimum_monthly_cost=5.0)
        self.assertEqual(
            sorted(task["resource"]["diskName"] for task in package["tasks"]), self.PACKAGED,
        )
        self.assertEqual(package["excludedByAcknowledgement"], {"accepted_risk": 1, "snoozed": 1})
        self.assertFalse(package["includeAcknowledged"])
        # Left-out opportunities are never lifecycle-registered.
        registered = sorted(row["resourceId"].rsplit("/", 1)[-1] for row in db.remediation_status())
        self.assertEqual(registered, self.PACKAGED)

        everything = db.remediation_package(minimum_monthly_cost=5.0, include_acknowledged=True)
        self.assertEqual(
            sorted(task["resource"]["diskName"] for task in everything["tasks"]), sorted(self.NAMES),
        )
        self.assertEqual(everything["excludedByAcknowledgement"], {"accepted_risk": 0, "snoozed": 0})
        self.assertTrue(everything["includeAcknowledged"])

    def test_exclusion_uses_the_status_in_force(self):
        kept, excluded = acks.remediation_exclusions([
            {"id": "open", "acknowledgement": None},
            {"id": "planned", "acknowledgement": {"status": "planned"}},
            {"id": "risk", "acknowledgement": {"status": "accepted_risk"}},
            {"id": "snoozed", "acknowledgement": {"status": "snoozed"}},
            {"id": "ended", "acknowledgement": {"status": "none", "snoozeExpired": True}},
        ])
        self.assertEqual([item["id"] for item in kept], ["open", "planned", "ended"])
        self.assertEqual(excluded, {"accepted_risk": 1, "snoozed": 1})


class RemediationPackageApiTests(_ApiTestCase):
    def test_package_endpoint_leaves_acknowledged_out_unless_asked(self):
        with patch("api.main.database") as database:
            database.remediation_package.return_value = {
                "tasks": [], "excludedByAcknowledgement": {"accepted_risk": 2, "snoozed": 1},
            }
            default = self.client.get("/api/remediation/servicenow-package")
            self.assertEqual(default.status_code, 200, default.text[:300])
            self.assertFalse(database.remediation_package.call_args.kwargs["include_acknowledged"])
            self.assertEqual(
                default.json()["excludedByAcknowledgement"], {"accepted_risk": 2, "snoozed": 1},
            )
            override = self.client.get("/api/remediation/servicenow-package?includeAcknowledged=true")
            self.assertEqual(override.status_code, 200, override.text[:300])
            self.assertTrue(database.remediation_package.call_args.kwargs["include_acknowledged"])


if __name__ == "__main__":
    unittest.main()
