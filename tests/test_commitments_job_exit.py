"""commitments_sync exit code: empty feeds fail only when a feed really errored.

A savings-plan inventory the tenant has not configured (401/403 -> note) and a
subscription where savings plans are not offered (404 -> note) are not errors.
"""

from contextlib import contextmanager
import unittest
from unittest.mock import MagicMock, patch

import api.jobs as jobs


def _database():
    database = MagicMock()
    database.integration.return_value = {"enabled": True, "subscriptions": [{"subscriptionId": "sub-1"}]}

    @contextmanager
    def lease(name):
        yield

    database.singleton_lease.side_effect = lease
    database.store_commitments.return_value = {"reservations": 0, "recommendations": 0}
    database.store_savings_plans.return_value = {"savingsPlans": 0, "recommendations": 0}
    return database


def _run(reservation_error="", sp_error="", sp_note="", recommendation_errors=None):
    commitments = {
        "reservations": [],
        "recommendations": [],
        "reservationError": reservation_error,
        "recommendationErrors": [],
    }
    savings = {
        "savingsPlans": [],
        "recommendations": [],
        "savingsPlanError": sp_error,
        "savingsPlanNote": sp_note,
        "recommendationErrors": recommendation_errors or [],
        "recommendationNotes": ["sub-1: savings plan recommendations not offered (HTTP 404)"],
    }
    with patch.object(jobs, "database", _database()), patch.object(
        jobs, "_credential", return_value=object()
    ), patch("api.commitments.fetch_commitments", return_value=commitments), patch(
        "api.commitments.fetch_savings_plans", return_value=savings
    ):
        return jobs.commitments_sync()


class CommitmentsSyncExitCodeTests(unittest.TestCase):
    def test_empty_tenant_with_notes_only_exits_zero(self):
        self.assertEqual(
            _run(sp_note="Savings Plan inventory not configured (HTTP 403); skipped."), 0
        )

    def test_empty_tenant_with_a_real_inventory_error_exits_one(self):
        self.assertEqual(_run(sp_error="Savings Plan inventory failed: HTTP 503: down"), 1)

    def test_empty_tenant_with_a_reservation_error_exits_one(self):
        self.assertEqual(_run(reservation_error="Reservation inventory failed: HTTP 500"), 1)

    def test_empty_tenant_with_a_recommendation_error_exits_one(self):
        self.assertEqual(_run(recommendation_errors=["sub-1 (P1Y): HTTP 500: boom"]), 1)


if __name__ == "__main__":
    unittest.main()
