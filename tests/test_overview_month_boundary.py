"""The overview card's month-to-date window, especially at month boundaries.

The bug these pin: the window derived its month from the FINALIZED END
rather than from today. Because that horizon sits two days back,
``end.replace(day=1)`` landed in the PRIOR month on the 1st and 2nd -- on
2026-09-01 the card reported 2026-08-01..08-30, a near-complete August, as
"September month to date". Verified pre-fix against seeded data: the card
returned $30,000 of July spend as August MTD on 2026-08-01.

budget_report hit the same period inversion and fixed it in c617ca3; this
brings the overview card onto the same anchoring.
"""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from api.database import FluxDatabase


def seeded_database(tmp: str, start: date, days: int) -> FluxDatabase:
    """A database with one $1,000 ActualCost row per day from ``start``."""
    database = FluxDatabase(Path(tmp) / "flux.duckdb")
    database.init()
    observed = datetime.now(timezone.utc)
    with database.connect() as db:
        for offset in range(days):
            db.execute(
                """
                INSERT INTO daily_cost_history VALUES (
                    'seed', ?, ?, 'ActualCost', 'sub-a',
                    '/id/res-1', 'Compute', 1000.0, 'USD', 'test'
                )
                """,
                [observed, start + timedelta(days=offset)],
            )
        db.commit()
    return database


class OverviewMonthBoundaryTests(unittest.TestCase):
    def test_first_of_month_does_not_report_last_month_as_this_month(self):
        """The exact regression: July's total shown as August MTD."""
        with TemporaryDirectory() as tmp:
            database = seeded_database(tmp, date(2026, 7, 1), 31)
            card = database._overview_period_comparison(
                as_of=date(2026, 8, 1)
            )
        # July holds $31,000. Pre-fix this returned $30,000 of it with
        # mtdStart 2026-07-01. Now there is simply nothing finalized yet.
        if card is not None:
            self.assertTrue(
                card["mtdStart"].startswith("2026-08"),
                f"August card anchored on {card['mtdStart']}",
            )
            self.assertEqual(card["mtdActual"], 0.0)

    def test_second_of_month_likewise(self):
        with TemporaryDirectory() as tmp:
            database = seeded_database(tmp, date(2026, 7, 1), 31)
            card = database._overview_period_comparison(
                as_of=date(2026, 8, 2)
            )
        if card is not None:
            self.assertTrue(card["mtdStart"].startswith("2026-08"))
            self.assertIsNone(card["mtdActual"])

    def test_third_of_month_opens_exactly_one_finalized_day(self):
        with TemporaryDirectory() as tmp:
            database = seeded_database(tmp, date(2026, 7, 1), 40)
            card = database._overview_period_comparison(
                as_of=date(2026, 8, 3)
            )
        self.assertIsNotNone(card)
        self.assertEqual(card["mtdStart"], "2026-08-01")
        self.assertEqual(card["mtdEnd"], "2026-08-01")
        self.assertEqual(card["mtdActual"], 1000.0)
        # Same one-day span on the prior side, not a whole month.
        self.assertEqual(card["priorStart"], "2026-07-01")
        self.assertEqual(card["priorEnd"], "2026-07-01")
        self.assertEqual(card["priorMtdActual"], 1000.0)

    def test_mid_month_compares_equal_day_spans(self):
        with TemporaryDirectory() as tmp:
            database = seeded_database(tmp, date(2026, 7, 1), 45)
            card = database._overview_period_comparison(
                as_of=date(2026, 8, 11)
            )
        self.assertIsNotNone(card)
        self.assertEqual(card["mtdStart"], "2026-08-01")
        self.assertEqual(card["mtdEnd"], "2026-08-09")
        self.assertEqual(card["priorStart"], "2026-07-01")
        self.assertEqual(card["priorEnd"], "2026-07-09")
        self.assertEqual(card["mtdActual"], 9000.0)
        self.assertEqual(card["priorMtdActual"], 9000.0)

    def test_empty_prior_window_is_unknown_not_zero(self):
        # Sprint 2026-10-17 task 1.6: no rows before 2026-08-01, so the July
        # span is unknown; it used to read "$0.00" on the Overview.
        with TemporaryDirectory() as tmp:
            database = seeded_database(tmp, date(2026, 8, 1), 20)
            card = database._overview_period_comparison(as_of=date(2026, 8, 11))
            fallback = database._overview_finalized_month_comparison(as_of=date(2026, 9, 1))
        self.assertEqual(card["mtdActual"], 9000.0)
        self.assertIsNone(card["priorMtdActual"])
        self.assertIsNone(card["deltaPercent"])
        self.assertEqual(fallback["mtdStart"], "2026-08-01")
        self.assertEqual(fallback["mtdActual"], 20000.0)
        self.assertIsNone(fallback["priorMtdActual"])
        self.assertIsNone(fallback["deltaPercent"])

    def test_window_month_never_diverges_across_a_full_year(self):
        """Property: for every day of 2026, the window stays in its month."""
        with TemporaryDirectory() as tmp:
            database = seeded_database(tmp, date(2025, 12, 1), 400)
            day = date(2026, 1, 1)
            while day < date(2027, 1, 1):
                card = database._overview_period_comparison(as_of=day)
                if card is None:
                    # Only legitimate before any day of the month finalizes.
                    self.assertLessEqual(
                        day.day, 2, f"{day}: card vanished mid-month"
                    )
                else:
                    self.assertEqual(
                        card["mtdStart"], day.replace(day=1).isoformat(),
                        f"{day}: window anchored on {card['mtdStart']}",
                    )
                day += timedelta(days=1)

    def test_finalized_month_fallback_on_the_first(self):
        """The 1st: last month's finalized days vs the same span before."""
        with TemporaryDirectory() as tmp:
            database = seeded_database(tmp, date(2026, 8, 1), 61)
            card = database._overview_finalized_month_comparison(
                as_of=date(2026, 10, 1)
            )
        self.assertIsNotNone(card)
        self.assertEqual(card["mtdStart"], "2026-09-01")
        self.assertEqual(card["mtdEnd"], "2026-09-29")
        self.assertEqual(card["priorStart"], "2026-08-01")
        self.assertEqual(card["priorEnd"], "2026-08-29")
        self.assertEqual(card["mtdActual"], 29000.0)
        self.assertEqual(card["priorMtdActual"], 29000.0)

    def test_finalized_month_fallback_on_the_second_covers_the_whole_month(self):
        with TemporaryDirectory() as tmp:
            database = seeded_database(tmp, date(2026, 8, 1), 61)
            card = database._overview_finalized_month_comparison(
                as_of=date(2026, 10, 2)
            )
        self.assertEqual(card["mtdEnd"], "2026-09-30")
        # A 30-day span against a 31-day month stops at day 30.
        self.assertEqual(card["priorEnd"], "2026-08-30")
        self.assertEqual(card["mtdActual"], 30000.0)

    def test_finalized_month_fallback_clamps_to_a_short_prior_month(self):
        with TemporaryDirectory() as tmp:
            database = seeded_database(tmp, date(2026, 2, 1), 60)
            card = database._overview_finalized_month_comparison(
                as_of=date(2026, 4, 2)
            )
        self.assertEqual(card["mtdStart"], "2026-03-01")
        self.assertEqual(card["mtdEnd"], "2026-03-31")
        self.assertEqual(card["priorEnd"], "2026-02-28")
        self.assertEqual(card["priorMtdActual"], 28000.0)

    def test_overview_offers_the_fallback_only_without_month_to_date(self):
        with TemporaryDirectory() as tmp:
            database = seeded_database(tmp, date(2026, 8, 1), 61)
            with patch("api.database.utc_now", return_value=datetime(2026, 10, 1, 12, tzinfo=timezone.utc)):
                first = database.overview()
            with patch("api.database.utc_now", return_value=datetime(2026, 9, 15, 12, tzinfo=timezone.utc)):
                mid = database.overview()
        self.assertIsNone(first["periodComparison"])
        self.assertEqual(first["finalizedMonthComparison"]["mtdStart"], "2026-09-01")
        self.assertIsNotNone(mid["periodComparison"])
        self.assertIsNone(mid["finalizedMonthComparison"])


if __name__ == "__main__":
    unittest.main()
