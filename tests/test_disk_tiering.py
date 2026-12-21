"""Premium SSD -> Standard SSD tier-down analysis: tiers, statuses, groups, savings.

Every disk, name and price here is synthetic.
"""

import unittest
from datetime import date

from api.disk_tiering import (
    ASR_REPLICA,
    ATTACHED,
    KEEP_PREMIUM,
    KEEP_VALIDATE,
    LATENCY_REVIEW,
    NO_METRICS,
    RESERVED,
    REVIEW,
    STRONG_CANDIDATE,
    UNATTACHED,
    DiskPriceBook,
    Thresholds,
    build_record,
    disk_group,
    evaluate,
    region_from_text,
    sort_records,
    standard_ssd_base_limits,
    summarize,
    tier_for_size,
    unit_block,
)

TODAY = date(2026, 9, 1)
SIZES = {1: 4, 2: 8, 3: 16, 4: 32, 6: 64, 10: 128, 15: 256, 20: 512, 30: 1024,
         40: 2048, 50: 4096, 60: 8192, 70: 16384, 80: 32767}


def price_rows(region="US West 3", currency="USD", tiers=(10, 15, 30, 50, 60, 70, 80)):
    rows = []
    for tier in tiers:
        rows.append({
            "meter_id": f"synthetic-p{tier}", "meter_name": f"P{tier} LRS Disk",
            "product": f"Premium SSD Managed Disks - P{tier} LRS - {region}",
            "unit_of_measure": "1/Month", "price_type": "Consumption",
            "unit_price": float(tier) * 10.0, "currency": currency,
            "effective_date": "01/01/2026 00:00:00",
        })
        rows.append({
            "meter_id": f"synthetic-e{tier}", "meter_name": f"E{tier} LRS Disk",
            "product": f"Standard SSD Managed Disks - E{tier} LRS - {region}",
            "unit_of_measure": "1/Month", "price_type": "Consumption",
            "unit_price": float(tier) * 4.0, "currency": currency,
            "effective_date": "01/01/2026 00:00:00",
        })
    rows.append({
        "meter_id": "synthetic-ops", "meter_name": "Disk Operations",
        "product": f"Standard SSD Managed Disks - LRS - {region}",
        "unit_of_measure": "10K", "price_type": "Consumption",
        "unit_price": 0.0025, "currency": currency, "effective_date": "01/01/2026",
    })
    return rows


def disk(size_tier=10, /, **overrides):
    value = {
        "diskId": f"/subscriptions/sub-a/resourcegroups/rg-a/providers/microsoft.compute/disks/app-{size_tier}-data",
        "name": f"app-{size_tier}-data",
        "subscriptionId": "sub-a",
        "subscriptionName": "Synthetic A",
        "resourceGroup": "rg-a",
        "region": "westus3",
        "skuName": "Premium_LRS",
        "sizeGib": SIZES[size_tier],
        "tier": f"P{size_tier}",
        "provisionedIops": 20000,
        "provisionedMbps": 900,
        "diskState": "Attached",
        "vmId": "/subscriptions/sub-a/resourcegroups/rg-a/providers/microsoft.compute/virtualmachines/app",
        "vmName": "app",
        "lun": "0",
        "tags": {},
    }
    value.update(overrides)
    return value


def stats(**overrides):
    value = {
        "hours": 720, "latencyHours": 720,
        "readIopsAvg": 0.0, "writeIopsAvg": 0.0,
        "readIopsP95": 0.0, "writeIopsP95": 0.0,
        "readIopsMax": 0.0, "writeIopsMax": 0.0,
        "readMbpsAvg": 0.0, "writeMbpsAvg": 0.0,
        "readMbpsP95": 0.0, "writeMbpsP95": 0.0,
        "readMbpsMax": 0.0, "writeMbpsMax": 0.0,
        "latencyP95": 1.0, "latencySpikeP95": 4.0,
        "queueP95": 0.01, "queueSpikeP95": 0.05,
    }
    value.update(overrides)
    return value


def assess(disk_value, stats_value, *, prices=None, thresholds=Thresholds()):
    book = prices if prices is not None else DiskPriceBook(price_rows(), today=TODAY)
    record = build_record(
        disk_value, stats_value, book,
        window_start="2026-08-02T00:00:00+00:00", window_end="2026-09-01T00:00:00+00:00",
        window_days=30, hours_per_month=730.0,
    )
    return evaluate(record, thresholds)


class TierTests(unittest.TestCase):
    def test_size_tiers(self):
        self.assertEqual(tier_for_size(4), 1)
        self.assertEqual(tier_for_size(4.5), 2)
        self.assertEqual(tier_for_size(128), 10)
        self.assertEqual(tier_for_size(129), 15)
        self.assertEqual(tier_for_size(32767), 80)
        self.assertIsNone(tier_for_size(32768))
        self.assertIsNone(tier_for_size(0))
        self.assertIsNone(tier_for_size(None))

    def test_standard_ssd_base_limits_match_the_workbook(self):
        for tier in (1, 4, 10, 30, 40, 50):
            self.assertEqual(standard_ssd_base_limits(tier), (500, 60))
        self.assertEqual(standard_ssd_base_limits(60), (2000, 400))
        self.assertEqual(standard_ssd_base_limits(70), (4000, 600))
        self.assertEqual(standard_ssd_base_limits(80), (6000, 750))

    def test_tier_fit_boundaries_on_iops_and_throughput(self):
        cases = [
            (50, 500, 60), (60, 2000, 400), (70, 4000, 600), (80, 6000, 750),
        ]
        for tier, iops, mbps in cases:
            with self.subTest(tier=tier):
                at_limit = assess(disk(tier), stats(readIopsP95=iops * 0.6, writeIopsP95=iops * 0.4,
                                                    readMbpsP95=mbps / 2, writeMbpsP95=mbps / 2))
                self.assertTrue(at_limit["fitsStandardTier"])
                self.assertEqual(at_limit["proposedTier"], f"StandardSSD_LRS E{tier}")
                over_iops = assess(disk(tier), stats(readIopsP95=iops, writeIopsP95=0.01))
                self.assertFalse(over_iops["fitsStandardTier"])
                self.assertEqual(over_iops["proposedTier"], KEEP_PREMIUM)
                self.assertIsNone(over_iops["monthlySavings"])
                self.assertIn(f"exceeds E{tier} base limit {iops:,} IOPS / {mbps:,} MB/s", over_iops["rationale"])
                over_mbps = assess(disk(tier), stats(readMbpsP95=mbps, writeMbpsP95=0.01))
                self.assertEqual(over_mbps["proposedTier"], KEEP_PREMIUM)

    def test_p95_total_sums_read_and_write_percentiles(self):
        record = assess(disk(10, provisionedIops=500, provisionedMbps=100),
                        stats(readIopsP95=30, writeIopsP95=20, readMbpsP95=2, writeMbpsP95=3))
        self.assertEqual(record["p95TotalIops"], 50)
        self.assertEqual(record["p95TotalMbps"], 5)
        self.assertAlmostEqual(record["iopsUtilization"], 0.10)
        self.assertAlmostEqual(record["throughputUtilization"], 0.05)
        self.assertAlmostEqual(record["headroom"], 0.90)


class StatusTests(unittest.TestCase):
    def status(self, thresholds=Thresholds(), **values):
        return assess(disk(10, provisionedIops=1000, provisionedMbps=100), stats(**values),
                      thresholds=thresholds)["status"]

    def test_utilisation_bands_are_inclusive_upper_bounds(self):
        self.assertEqual(self.status(readIopsP95=100), STRONG_CANDIDATE)  # exactly 10%
        self.assertEqual(self.status(readIopsP95=100.1), REVIEW)
        self.assertEqual(self.status(readIopsP95=250), REVIEW)  # exactly 25%
        self.assertEqual(self.status(readIopsP95=250.1), KEEP_VALIDATE)

    def test_the_busier_of_iops_and_throughput_decides(self):
        self.assertEqual(self.status(readIopsP95=50, readMbpsP95=20), REVIEW)

    def test_latency_and_queue_guardrails_override_utilisation(self):
        self.assertEqual(self.status(latencyP95=50.0), STRONG_CANDIDATE)
        self.assertEqual(self.status(latencyP95=50.01), LATENCY_REVIEW)
        self.assertEqual(self.status(queueP95=2.0), STRONG_CANDIDATE)
        self.assertEqual(self.status(queueP95=2.01), LATENCY_REVIEW)
        self.assertEqual(self.status(readIopsP95=900, queueP95=3), LATENCY_REVIEW)

    def test_missing_latency_passes_the_guardrail_and_missing_io_means_no_metrics(self):
        self.assertEqual(self.status(latencyP95=None, queueP95=None), STRONG_CANDIDATE)
        record = assess(disk(10), None)
        self.assertEqual(record["status"], NO_METRICS)
        self.assertIsNone(record["iopsUtilization"])
        self.assertIsNone(record["headroom"])

    def test_zero_provisioned_limit_yields_no_utilisation(self):
        record = assess(disk(10, provisionedIops=0, provisionedMbps=0, tier="", sizeGib=None),
                        stats(readIopsP95=5))
        self.assertIsNone(record["iopsUtilization"])
        self.assertEqual(record["status"], NO_METRICS)

    def test_what_if_thresholds_re_sort_disks(self):
        loose = Thresholds().with_overrides(strong_max_utilization=0.3, review_max_utilization=0.5)
        self.assertEqual(self.status(readIopsP95=200), REVIEW)
        self.assertEqual(self.status(thresholds=loose, readIopsP95=200), STRONG_CANDIDATE)
        with self.assertRaises(ValueError):
            Thresholds().with_overrides(strong_max_utilization=0.4, review_max_utilization=0.2)

    def test_thresholds_from_environment(self):
        env = {
            "FLUX_DISK_TIER_STRONG_MAX_UTILIZATION": "0.05",
            "FLUX_DISK_TIER_LATENCY_REVIEW_MS": "25",
        }
        value = Thresholds.from_env(env)
        self.assertEqual(value.strong_max_utilization, 0.05)
        self.assertEqual(value.latency_review_ms, 25)
        self.assertEqual(value.review_max_utilization, 0.25)
        self.assertEqual(Thresholds.from_env({"FLUX_DISK_TIER_STRONG_MAX_UTILIZATION": "0.9"}), Thresholds())
        self.assertEqual(Thresholds.from_dict(value.as_dict()), value)


class GroupTests(unittest.TestCase):
    def test_state_and_asr_artifacts_decide_the_group(self):
        self.assertEqual(disk_group("Attached", "vm-data-00", {}), ATTACHED)
        self.assertEqual(disk_group("reserved", "vm-data-00", {}), RESERVED)
        self.assertEqual(disk_group("Unattached", "vm-data-00", {}), UNATTACHED)
        self.assertEqual(disk_group("Unattached", "vm-data-00-ASRReplica", {}), ASR_REPLICA)
        self.assertEqual(disk_group("ActiveSAS", "asrseeddisk-vm-vm-0000", {}), ASR_REPLICA)
        self.assertEqual(disk_group("Unattached", "vm-data-00", {"ASR-ReplicaDisk": "true"}), ASR_REPLICA)
        # The workbook's rule: "asr" anywhere in the name of a disk without a VM.
        self.assertEqual(disk_group("Unattached", "dbasr01-data-02", {}), ASR_REPLICA)
        self.assertEqual(disk_group("ActiveSAS", "exported-disk", {}), UNATTACHED)
        # A replica attached after failover is a normal attached disk.
        self.assertEqual(disk_group("Attached", "vm-data-00-ASRReplica", {}), ATTACHED)

    def test_opportunity_eligibility_by_group_and_status(self):
        strong = stats(readIopsP95=10)
        cases = [
            (dict(diskState="Attached"), strong, True),
            (dict(diskState="Reserved"), strong, True),
            (dict(diskState="Reserved"), None, True),
            (dict(diskState="Unattached", name="app-data-ASRReplica"), None, True),
            (dict(diskState="Attached"), None, False),
            (dict(diskState="Unattached"), None, False),
            (dict(diskState="Attached"), stats(readIopsP95=10, queueP95=5), False),
            (dict(diskState="Attached"), stats(readIopsP95=4000, readMbpsP95=5), False),
        ]
        for overrides, stats_value, eligible in cases:
            with self.subTest(overrides=overrides, stats=bool(stats_value)):
                record = assess(disk(30, provisionedIops=5000, provisionedMbps=200, **overrides), stats_value)
                self.assertEqual(record["opportunityEligible"], eligible)

    def test_active_sas_note(self):
        record = assess(disk(10, diskState="ActiveSAS"), None)
        self.assertIn("SAS export active", record["notes"])


class SavingsTests(unittest.TestCase):
    def test_saving_is_list_difference_net_of_transactions(self):
        # P70 700.00/mo, E70 280.00/mo, $25 per 100M operations.
        record = assess(
            disk(70, provisionedIops=18000, provisionedMbps=750),
            stats(readIopsAvg=6.0, writeIopsAvg=1.2, readIopsP95=150, writeIopsP95=40,
                  readMbpsP95=1.5, writeMbpsP95=1.1),
        )
        transactions = 7.2 * 730 * 3600 * 25 / 100_000_000  # 4.7304
        self.assertAlmostEqual(record["estimatedTransactionsMonthly"], round(transactions, 2))
        self.assertEqual(record["monthlySavings"], round(700.0 - 280.0 - transactions, 2))
        self.assertEqual(record["annualSavings"], round(record["monthlySavings"] * 12, 2))
        self.assertEqual(record["status"], STRONG_CANDIDATE)
        self.assertEqual(
            record["rationale"],
            "Draft: P95 190 IOPS / 2.6 MB/s fits E70 (4,000 / 600). P70 $700.00 -> E70 "
            "$280.00, less est. transactions $4.73 = $415.27/mo.",
        )

    def test_transactions_above_the_tier_saving_keep_premium(self):
        record = assess(disk(10), stats(readIopsAvg=100.0, readIopsP95=200))
        # 100 IOPS x 730 h x 3600 s x $25/100M = $65.70 > $60 tier saving.
        self.assertEqual(record["proposedTier"], KEEP_PREMIUM)
        self.assertIsNone(record["monthlySavings"])
        self.assertIn("est. Standard SSD transactions $65.70/mo exceed the $60.00 tier saving", record["rationale"])

    def test_no_metric_disks_save_the_tier_difference(self):
        record = assess(disk(15, diskState="Unattached", name="app-15-data-ASRReplica"), None)
        self.assertEqual(record["group"], ASR_REPLICA)
        self.assertEqual(record["status"], NO_METRICS)
        self.assertEqual(record["monthlySavings"], 150.0 - 60.0)
        self.assertIn("ASR replica - the tier applies to the VM after failover", record["rationale"])
        self.assertIn("Site Recovery replication settings, not on the disk", record["reason"])

    def test_missing_price_claims_no_saving(self):
        record = assess(disk(10, region="uksouth"), stats(readIopsP95=5))
        self.assertEqual(record["proposedTier"], "StandardSSD_LRS E10")
        self.assertIsNone(record["monthlySavings"])
        self.assertFalse(record["opportunityEligible"])
        self.assertIn("Premium SSD P10", record["priceMissing"])

    def test_performance_tier_override_bills_the_higher_premium_tier(self):
        record = assess(disk(10, tier="P30", provisionedIops=5000, provisionedMbps=200), stats(readIopsP95=5))
        self.assertEqual(record["premiumTier"], 30)
        self.assertEqual(record["standardTier"], 10)
        self.assertEqual(record["monthlySavings"], 300.0 - 40.0)
        self.assertIn("performance tier P30 set above size tier P10", record["notes"])

    def test_zrs_disk_priced_at_lrs_rates_when_no_zrs_price(self):
        record = assess(disk(10, skuName="Premium_ZRS"), stats(readIopsP95=5))
        self.assertEqual(record["proposedTier"], "StandardSSD_ZRS E10")
        self.assertTrue(record["priceFallback"])
        self.assertIn("ZRS disk priced at LRS rates", record["notes"])

    def test_premium_price_at_or_below_standard_claims_no_saving(self):
        # P10 at 30.00 against E10 at 40.00 is a price-sheet error, not a reason to keep Premium.
        rows = [{**row, "unit_price": 30.0} if row["meter_id"] == "synthetic-p10" else row for row in price_rows()]
        record = assess(disk(10), stats(readIopsP95=5), prices=DiskPriceBook(rows, today=TODAY))
        self.assertEqual(record["proposedTier"], "StandardSSD_LRS E10")
        self.assertIsNone(record["monthlySavings"])
        self.assertFalse(record["opportunityEligible"])
        self.assertIn("Premium SSD P10", record["priceMissing"])
        self.assertIsNone(record["premiumMonthlyPrice"])


class PriceBookTests(unittest.TestCase):
    def test_sap_special_and_zero_prices_never_win_the_premium_tie(self):
        # The live sheet lists "P40 - SAP Special LRS Disk" at $0.00 in every region (2026-09-13),
        # which priced every P40 disk at $0 and turned its saving negative.
        rows = price_rows(tiers=(40,))
        rows.append({**rows[0], "meter_id": "synthetic-sap", "meter_name": "P40 - SAP Special LRS Disk",
                     "product": "Premium SSD Managed Disks - P40 - SAP Special LRS - US West 3", "unit_price": 0.0})
        rows.append({**rows[0], "meter_id": "synthetic-free", "unit_price": 0.0})
        book = DiskPriceBook(rows, today=TODAY)
        self.assertEqual(book.disk_monthly("westus3", "premium", 40, "LRS").amount, 400.0)
        record = assess(disk(40, provisionedIops=7500, provisionedMbps=250), stats(readIopsP95=20), prices=book)
        self.assertEqual(record["status"], STRONG_CANDIDATE)
        self.assertEqual(record["monthlySavings"], 400.0 - 160.0)

    def test_region_aliases_longest_first(self):
        self.assertEqual(region_from_text("US West 3"), "westus3")
        self.assertEqual(region_from_text("West US 3"), "westus3")
        self.assertEqual(region_from_text("US West"), "westus")
        self.assertEqual(region_from_text("US West Central"), "westcentralus")
        self.assertEqual(region_from_text("EU North"), "northeurope")
        self.assertEqual(region_from_text("IN Central"), "centralindia")
        self.assertEqual(region_from_text("US West 9"), "")

    def test_units_normalise(self):
        self.assertEqual(unit_block("1/Month"), (1, "month"))
        self.assertEqual(unit_block("1 Month"), (1, "month"))
        self.assertEqual(unit_block("100 Hours"), (100, "hour"))
        self.assertEqual(unit_block("10K"), (10000, "count"))
        self.assertEqual(unit_block("10,000"), (10000, "count"))
        self.assertIsNone(unit_block("1 GB/Month"))

    def test_book_selects_in_force_prices_and_fails_closed_on_mixed_currency(self):
        rows = price_rows(region="West US 3", tiers=(10,))
        rows.append({**rows[0], "unit_price": 999.0, "effective_date": "2027-01-01"})
        rows.append({**rows[0], "unit_price": 1.0, "price_type": "ReservedInstance"})
        rows.append({**rows[0], "product": "Premium SSD v2 Managed Disks - LRS - West US 3", "unit_price": 2.0})
        rows.append({**rows[0], "meter_name": "P10 LRS Disk Mount", "unit_price": 3.0})
        rows.append({**rows[1], "unit_of_measure": "100 Hours", "unit_price": 1.0, "effective_date": "01/01/2025"})
        rows.append({**rows[0], "product": "Premium SSD Managed Disks - P10 LRS - Nowhere"})
        book = DiskPriceBook(rows, today=TODAY)
        self.assertEqual(book.status, "ok")
        self.assertEqual(book.disk_monthly("westus3", "premium", 10, "LRS").amount, 100.0)
        self.assertEqual(book.disk_monthly("westus3", "standard", 10, "LRS").amount, 40.0)
        self.assertAlmostEqual(book.operations_per_100m("westus3", "LRS", 10).amount, 25.0)
        self.assertEqual(book.unresolved_regions, 1)

        hourly = DiskPriceBook(
            [{**price_rows(tiers=(10,))[0], "unit_of_measure": "100 Hours", "unit_price": 10.0}],
            today=TODAY,
        )
        self.assertAlmostEqual(hourly.disk_monthly("westus3", "premium", 10, "LRS").amount, 73.0)

        mixed = DiskPriceBook(price_rows(tiers=(10,)) + price_rows(region="UK South", currency="GBP", tiers=(10,)), today=TODAY)
        self.assertEqual(mixed.status, "mixed_currency")
        self.assertIsNone(mixed.disk_monthly("westus3", "premium", 10, "LRS"))


class SummaryTests(unittest.TestCase):
    def test_matrix_and_headline_follow_the_workbook_formulas(self):
        records = [
            {"group": ATTACHED, "status": STRONG_CANDIDATE, "annualSavings": 1200.0},
            {"group": ATTACHED, "status": STRONG_CANDIDATE, "annualSavings": 300.0},
            {"group": ATTACHED, "status": REVIEW, "annualSavings": 240.0},
            {"group": ATTACHED, "status": KEEP_VALIDATE, "annualSavings": None},
            {"group": ATTACHED, "status": LATENCY_REVIEW, "annualSavings": 60.0},
            {"group": RESERVED, "status": STRONG_CANDIDATE, "annualSavings": 100.0},
            {"group": RESERVED, "status": NO_METRICS, "annualSavings": 50.0},
            {"group": RESERVED, "status": REVIEW, "annualSavings": 70.0},
            {"group": ASR_REPLICA, "status": NO_METRICS, "annualSavings": 900.0},
            {"group": UNATTACHED, "status": NO_METRICS, "annualSavings": 30.0},
        ]
        summary = summarize(records)
        headline = summary["headline"]
        self.assertEqual(headline["switchNowAttached"], {"disks": 2, "annualSavings": 1500.0, "monthlySavings": 125.0})
        self.assertEqual(headline["switchNowDeallocated"]["annualSavings"], 150.0)
        self.assertEqual(headline["switchNowDeallocated"]["disks"], 2)
        self.assertEqual(headline["switchNow"]["annualSavings"], 1650.0)
        self.assertEqual(headline["reviewAttached"]["annualSavings"], 240.0)
        self.assertEqual(headline["asrDecision"]["annualSavings"], 900.0)
        self.assertEqual(headline["unattached"]["annualSavings"], 30.0)
        # "Everything that fits and nets a saving" counts the 9 disks that do, not all 10.
        self.assertEqual(headline["potential"], {"disks": 9, "annualSavings": 2950.0, "monthlySavings": 245.83})
        keep = next(row for row in summary["matrix"] if row["status"] == KEEP_VALIDATE)
        self.assertEqual(keep["groups"][ATTACHED], {"disks": 1, "annualSavings": 0.0})
        self.assertEqual(summary["groupTotals"][RESERVED]["disks"], 3)

    def test_records_sort_by_monthly_saving_with_blanks_last(self):
        ordered = sort_records([
            {"diskName": "b", "monthlySavings": None},
            {"diskName": "a", "monthlySavings": 5.0},
            {"diskName": "c", "monthlySavings": 50.0},
        ])
        self.assertEqual([item["diskName"] for item in ordered], ["c", "a", "b"])


if __name__ == "__main__":
    unittest.main()


class WebJobScheduleTests(unittest.TestCase):
    def test_runs_off_the_advisor_sync_window(self):
        # flux-advisor queues a sync at :45 of hours 0/6/12/18 and the sync
        # worker holds the writer lease for minutes afterwards (confidence,
        # valuation, snapshot copy); disk tiering at the same minute exited
        # lease-busy three times on 2026-10-13. It runs three hours later.
        import json
        from pathlib import Path

        root = Path(__file__).resolve().parents[1] / "App_Data" / "jobs" / "triggered"
        tiering = json.loads((root / "flux-disk-tiering" / "settings.job").read_text())
        advisor = json.loads((root / "flux-advisor" / "settings.job").read_text())
        self.assertEqual(tiering["schedule"], "0 45 3/6 * * *")
        self.assertEqual(advisor["schedule"], "0 45 */6 * * *")
        self.assertTrue(tiering["is_singleton"])
