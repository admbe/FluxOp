from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from http.client import InvalidURL
from io import BytesIO
import re
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, unquote, urlsplit

import http.client

from api.commitments import (
    BENEFIT_RECOMMENDATION_TERMS,
    benefit_recommendations_url,
    fetch_savings_plans,
    normalize_recommendation,
    normalize_reservation,
    normalize_sp_recommendation,
)
from api.database import FluxDatabase
from api.semantic_layer import SemanticQuery


RESERVATION_ITEM = {
    "id": (
        "/providers/microsoft.capacity/reservationOrders/order-1"
        "/reservations/res-1"
    ),
    "name": "res-1",
    "location": "westus3",
    "sku": {"name": "Standard_D2as_v5"},
    "properties": {
        "displayName": "Prod compute block",
        "reservedResourceType": "VirtualMachines",
        "quantity": 10,
        "term": "P1Y",
        "appliedScopeType": "Shared",
        "provisioningState": "Succeeded",
        "expiryDate": "2027-03-01",
        "utilization": {
            "aggregates": [
                {"grain": 1.0, "value": 62.5},
                {"grain": 7.0, "value": 71.0},
                {"grain": 30.0, "value": 68.4},
            ]
        },
    },
}

RECOMMENDATION_ITEM = {
    "id": "/subscriptions/sub-1/providers/x/reservationRecommendations/r1",
    "location": "westus3",
    "properties": {
        "scope": "Single",
        "resourceType": "virtualmachines",
        "skuName": "Standard_E2as_v7",
        "term": "P1Y",
        "lookBackPeriod": "Last30Days",
        "recommendedQuantity": 4,
        "costWithNoReservedInstances": 12000.0,
        "totalCostWithReservedInstances": 8400.0,
        "netSavings": 3600.0,
    },
}

SP_RECOMMENDATION_ITEM = {
    "id": "/subscriptions/sub-2/providers/Microsoft.CostManagement/benefitRecommendations/00000000-0000-0000-0000-000000000000",
    "kind": "SavingsPlan",
    "properties": {
        "allRecommendationDetails": {
            "value": [
                {"commitmentAmount": 0.164, "savingsAmount": 21.424},
                {"commitmentAmount": 0.161, "savingsAmount": 14.124},
            ]
        },
        "armSkuName": "Compute_Savings_Plan",
        "commitmentGranularity": "Hourly",
        "costWithoutBenefit": 218.267,
        "currencyCode": "USD",
        "firstConsumptionDate": "2026-09-18T00:00:00Z",
        "lastConsumptionDate": "2026-10-18T00:00:00Z",
        "lookBackPeriod": "Last30Days",
        "recommendationDetails": {
            "averageUtilizationPercentage": 99.33,
            "benefitCost": 52.002,
            "commitmentAmount": 0.164,
            "coveragePercentage": 54.609,
            "overageCost": 144.841,
            "savingsAmount": 21.424,
            "savingsPercentage": 9.815,
            "totalCost": 196.843,
            "wastageCost": 0.035,
        },
        "scope": "Shared",
        "term": "P1Y",
        "totalHours": 720,
        "usage": {"charges": [1, 1, 0, 2], "usageGrain": "Hourly"},
    },
}


class CommitmentNormalizationTests(unittest.TestCase):
    def test_reservation_normalizes_utilization_and_identity(self):
        row = normalize_reservation(RESERVATION_ITEM)
        self.assertEqual(row["orderId"], "order-1")
        self.assertEqual(row["sku"], "Standard_D2as_v5")
        self.assertEqual(row["quantity"], 10)
        self.assertEqual(row["utilization7d"], 71.0)
        self.assertEqual(row["utilization30d"], 68.4)
        self.assertEqual(row["expiryDate"], "2027-03-01")

    def test_reservation_tolerates_missing_fields(self):
        row = normalize_reservation({"id": "x"})
        self.assertEqual(row["quantity"], 0)
        self.assertIsNone(row["utilization30d"])
        self.assertIsNone(row["expiryDate"])

    def test_recommendation_normalizes_costs(self):
        row = normalize_recommendation(RECOMMENDATION_ITEM, "sub-1", "Prod")
        self.assertEqual(row["sku"], "Standard_E2as_v7")
        self.assertEqual(row["netSavings"], 3600.0)
        self.assertEqual(row["recommendedQuantity"], 4.0)
        self.assertEqual(row["subscriptionName"], "Prod")

    def test_sp_recommendation_normalizes_benefit_recommendation(self):
        row = normalize_sp_recommendation(SP_RECOMMENDATION_ITEM, "sub-2", "Lab")
        self.assertEqual(row["kind"], "SavingsPlan")
        self.assertEqual(row["subscriptionName"], "Lab")
        self.assertEqual(row["scope"], "Shared")
        self.assertEqual(row["lookBack"], "Last30Days")
        self.assertEqual(row["term"], "P1Y")
        self.assertEqual(row["recommendedCommitment"], 0.164)
        self.assertEqual(row["candidateCommitments"], [0.164, 0.161])
        self.assertEqual(row["savingsAmount"], 21.424)
        self.assertEqual(row["savingsPercentage"], 9.815)
        self.assertEqual(row["costWithoutCommitment"], 218.267)
        self.assertEqual(row["benefitCost"], 52.002)
        self.assertEqual(row["overageCost"], 144.841)
        self.assertEqual(row["wasteCost"], 0.035)
        self.assertEqual(row["coverage"], 54.609)
        self.assertEqual(row["utilization"], 99.33)
        self.assertEqual(row["currency"], "USD")
        self.assertEqual(row["firstConsumptionDate"], "2026-09-18T00:00:00Z")
        self.assertEqual(row["hourlyChargeSeries"], [1, 1, 0, 2])

    def test_sp_recommendation_tolerates_missing_fields(self):
        row = normalize_sp_recommendation({"kind": "SavingsPlan"}, "sub-2", "Lab")
        self.assertIsNone(row["recommendedCommitment"])
        self.assertEqual(row["candidateCommitments"], [])
        self.assertEqual(row["hourlyChargeSeries"], [])
        self.assertEqual(row["currency"], "")


class _Credential:
    def get_token(self, scope):
        class _Token:
            token = "t"

        return _Token()


def _http_error(url: str, code: int, message: str) -> HTTPError:
    body = ('{"error": {"code": "x", "message": "%s"}}' % message).encode()
    return HTTPError(url, code, "error", {}, BytesIO(body))


class BenefitRecommendationsUrlTests(unittest.TestCase):
    """The real URL must pass http.client's validation (the 2026-10-20 job crash)."""

    def test_url_has_no_characters_http_client_rejects(self):
        url = benefit_recommendations_url(
            "https://management.azure.com/", "sub-1", "Last30Days", "P1Y"
        )
        disallowed = getattr(http.client, "_contains_disallowed_url_pchar_re", None) or re.compile(
            "[\x00-\x20\x7f]"
        )
        self.assertIsNone(disallowed.search(url), url)
        parts = urlsplit(url)
        self.assertEqual(parts.scheme, "https")
        self.assertEqual(parts.netloc, "management.azure.com")
        self.assertEqual(
            parts.path,
            "/subscriptions/sub-1/providers/Microsoft.CostManagement/benefitRecommendations",
        )
        query = parse_qs(parts.query, strict_parsing=True)
        self.assertEqual(query["api-version"], ["2024-08-01"])
        self.assertEqual(
            query["$filter"],
            ["properties/lookBackPeriod eq 'Last30Days' AND properties/term eq 'P1Y'"],
        )
        self.assertEqual(
            query["$expand"], ["properties/usage,properties/allRecommendationDetails"]
        )

    def test_url_is_accepted_by_http_client_request_validation(self):
        url = benefit_recommendations_url(
            "https://management.azure.com", "sub-1", "Last30Days", "P3Y"
        )
        parts = urlsplit(url)
        connection = http.client.HTTPSConnection("management.azure.com")
        try:
            # putrequest is where InvalidURL was raised in production; it
            # validates the path before any socket is opened.
            connection.putrequest("GET", f"{parts.path}?{parts.query}", skip_host=True)
        except InvalidURL as error:
            self.fail(f"http.client rejected the URL: {error}")
        finally:
            connection.close()


class SavingsPlanFetchTests(unittest.TestCase):
    """fetch_savings_plans against a fake ARM: one call per subscription and term."""

    def _run(self, responder):
        with patch("api.commitments._get_json", responder):
            return fetch_savings_plans(
                credential=_Credential(),
                management_endpoint="https://management.example.invalid/",
                subscriptions=[
                    {"subscriptionId": "sub-1", "label": "Cancelled"},
                    {"subscriptionId": "sub-2", "label": "Lab"},
                ],
                timeout_seconds=5,
            )

    def test_404_is_not_offered_not_an_error(self):
        urls: list[str] = []

        def responder(url, token, timeout_seconds):
            urls.append(url)
            if "/savingsPlanOrders" in url:
                raise _http_error(url, 403, "AuthorizationFailed")
            self.assertIn("/providers/Microsoft.CostManagement/benefitRecommendations", url)
            self.assertIn("api-version=2024-08-01", url)
            if "/subscriptions/sub-1/" in url:
                raise _http_error(url, 404, "The resource type could not be found")
            return {"value": [SP_RECOMMENDATION_ITEM]}

        result = self._run(responder)
        self.assertEqual(result["recommendationErrors"], [])
        self.assertEqual(len(result["recommendationNotes"]), 1)
        self.assertIn("Cancelled", result["recommendationNotes"][0])
        self.assertIn("not offered", result["recommendationNotes"][0])
        self.assertIn("HTTP 404", result["recommendationNotes"][0])
        # sub-1 stops after its first 404; sub-2 is asked once per term.
        self.assertEqual(
            len([u for u in urls if "benefitRecommendations" in u]),
            1 + len(BENEFIT_RECOMMENDATION_TERMS),
        )
        for term in BENEFIT_RECOMMENDATION_TERMS:
            self.assertTrue(any(f"properties/term eq '{term}'" in unquote(u) for u in urls))
        self.assertEqual(len(result["recommendations"]), len(BENEFIT_RECOMMENDATION_TERMS))
        self.assertEqual({r["subscriptionId"] for r in result["recommendations"]}, {"sub-2"})
        self.assertEqual(result["savingsPlans"], [])
        # 403 on the inventory: not configured for this tenant, not an error.
        self.assertEqual(result["savingsPlanError"], "")
        self.assertIn("not configured (HTTP 403)", result["savingsPlanNote"])
        self.assertIn("skipped", result["savingsPlanNote"])
        self.assertIn("Savings plan reader", result["savingsPlanNote"])
        self.assertIn("/providers/Microsoft.BillingBenefits", result["savingsPlanNote"])
        self.assertNotIn("Reservations Reader' role", result["savingsPlanNote"])

    def test_inventory_401_is_not_configured(self):
        def responder(url, token, timeout_seconds):
            if "/savingsPlanOrders" in url:
                raise _http_error(url, 401, "Unauthorized")
            return {"value": []}

        result = self._run(responder)
        self.assertEqual(result["savingsPlanError"], "")
        self.assertIn("not configured (HTTP 401)", result["savingsPlanNote"])

    def test_inventory_server_error_is_still_an_error(self):
        def responder(url, token, timeout_seconds):
            if "/savingsPlanOrders" in url:
                raise _http_error(url, 503, "ServiceUnavailable")
            return {"value": []}

        result = self._run(responder)
        self.assertEqual(result["savingsPlanNote"], "")
        self.assertIn("HTTP 503", result["savingsPlanError"])
        self.assertTrue(result["savingsPlanError"].startswith("Savings Plan inventory failed"))

    def test_inventory_transport_error_is_still_an_error(self):
        from urllib.error import URLError

        def responder(url, token, timeout_seconds):
            if "/savingsPlanOrders" in url:
                raise URLError("name resolution failed")
            return {"value": []}

        result = self._run(responder)
        self.assertEqual(result["savingsPlanNote"], "")
        self.assertIn("name resolution failed", result["savingsPlanError"])

    def test_http_client_exceptions_are_recorded_not_raised(self):
        def responder(url, token, timeout_seconds):
            if "/savingsPlanOrders" in url:
                return {"value": []}
            raise InvalidURL("URL can't contain control characters")

        result = self._run(responder)
        self.assertEqual(result["recommendations"], [])
        self.assertEqual(len(result["recommendationErrors"]), 2 * len(BENEFIT_RECOMMENDATION_TERMS))
        self.assertTrue(all("control characters" in e for e in result["recommendationErrors"]))

    def test_other_http_errors_are_recorded_per_term(self):
        def responder(url, token, timeout_seconds):
            if "/savingsPlanOrders" in url:
                return {"value": []}
            raise _http_error(url, 500, "boom")

        result = self._run(responder)
        self.assertEqual(result["recommendations"], [])
        self.assertEqual(result["recommendationNotes"], [])
        self.assertEqual(len(result["recommendationErrors"]), 2 * len(BENEFIT_RECOMMENDATION_TERMS))
        self.assertTrue(all("HTTP 500" in e for e in result["recommendationErrors"]))

    def test_non_savings_plan_kinds_are_skipped(self):
        def responder(url, token, timeout_seconds):
            if "/savingsPlanOrders" in url:
                return {"value": []}
            return {"value": [dict(SP_RECOMMENDATION_ITEM, kind="Reservation")]}

        result = self._run(responder)
        self.assertEqual(result["recommendations"], [])
        self.assertEqual(result["recommendationErrors"], [])


class CommitmentStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.database = FluxDatabase(Path(self.temp.name) / "c.duckdb")
        self.database.init()

    def tearDown(self):
        self.temp.cleanup()

    def _store(self, snapshot: str, utilization: float) -> None:
        reservation = dict(
            normalize_reservation(RESERVATION_ITEM), utilization30d=utilization
        )
        self.database.store_commitments(
            snapshot,
            [reservation],
            [normalize_recommendation(RECOMMENDATION_ITEM, "sub-1", "Prod")],
        )

    def test_current_views_follow_latest_snapshot(self):
        self._store("run-1", 50.0)
        self._store("run-2", 90.0)
        with self.database.connect(read_only=True) as db:
            rows = db.execute(
                "SELECT utilization_30d FROM reservation_inventory_current"
            ).fetchall()
        self.assertEqual([row[0] for row in rows], [90.0])

    def test_partial_run_preserves_other_feed(self):
        self._store("run-1", 50.0)
        # A later run where inventory was denied but recommendations
        # returned must not blank the reservation view.
        self.database.store_commitments(
            "run-2",
            [],
            [normalize_recommendation(RECOMMENDATION_ITEM, "sub-1", "Prod")],
        )
        with self.database.connect(read_only=True) as db:
            reservations = db.execute(
                "SELECT COUNT(*) FROM reservation_inventory_current"
            ).fetchone()[0]
            recommendations = db.execute(
                "SELECT COUNT(*) FROM reservation_recommendations_current"
            ).fetchone()[0]
        self.assertEqual(reservations, 1)
        self.assertEqual(recommendations, 1)

    def test_semantic_models_answer_utilization_questions(self):
        self._store("run-1", 68.4)
        utilization = self.database.run_semantic_query(
            SemanticQuery(
                model="commitments",
                measures=(
                    "reservation_count",
                    "average_utilization_30d",
                    "underused_reservations",
                    "expiring_within_90d",
                ),
            )
        )
        row = utilization["rows"][0]
        self.assertEqual(row[0], 1)
        self.assertEqual(row[1], 68.4)
        self.assertEqual(row[2], 1, "68.4% is under the 80% threshold")

        recommendations = self.database.run_semantic_query(
            SemanticQuery(
                model="commitment_recommendations",
                measures=("net_savings", "recommended_quantity"),
                dimensions=("subscription_name",),
            )
        )
        self.assertEqual(recommendations["rows"][0][1], 3600.0)


if __name__ == "__main__":
    unittest.main()
