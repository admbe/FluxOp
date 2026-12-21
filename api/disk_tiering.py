"""Premium SSD to Standard SSD tier-down analysis (docs/DISK-TIERING.md).

Native Flux version of the offline "Disk Performance Analysis" workbook. Every
function here is pure arithmetic over governed inputs -- a disk inventory row,
hourly-rollup statistics and price-sheet quotes -- so each status, proposed
tier and saving can be explained line by line and re-evaluated under different
thresholds without touching Azure or the database.

The workbook's method, which this module reproduces:

* Utilisation is P95 total IOPS and P95 total MB/s (read P95 + write P95, each
  the 95th percentile of hourly peaks) against the disk's provisioned limits
  from Azure Resource Graph, which reflect any performance-tier override.
* Status: no utilisation -> "No metrics in window"; P95 latency or queue depth
  above its guardrail -> "Latency / Queue Review"; max utilisation within the
  strong band -> "Strong Candidate"; within the review band -> "Review";
  otherwise "Keep / Validate". A missing latency value passes the guardrail.
* Proposed tier: the same-size Standard SSD tier, only when P95 total IOPS and
  MB/s fit its base limits (bursting ignored).
* Monthly saving: Premium list price - Standard list price - estimated
  Standard SSD transaction charges (average read+write IOPS x hours x 3,600 x
  regional price per operation). No positive net saving -> keep Premium.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Iterable, Mapping, NamedTuple

METHOD_VERSION = "disk-tier-down-v1"
# The opportunity family. Flux derives the public kind as 'flux_' || family,
# so opportunities and the Overview's governed signals read it as
# "flux_disk_tier_down".
OPPORTUNITY_FAMILY = "disk_tier_down"
OPPORTUNITY_KIND = f"flux_{OPPORTUNITY_FAMILY}"
SECONDS_PER_HOUR = 3600
OPERATIONS_PRICE_BLOCK = 100_000_000  # transaction prices are stated per 100M

STRONG_CANDIDATE = "Strong Candidate"
REVIEW = "Review"
LATENCY_REVIEW = "Latency / Queue Review"
KEEP_VALIDATE = "Keep / Validate"
NO_METRICS = "No metrics in window"
STATUSES = (STRONG_CANDIDATE, REVIEW, LATENCY_REVIEW, KEEP_VALIDATE, NO_METRICS)

ATTACHED = "Attached"
RESERVED = "Reserved (VM deallocated)"
ASR_REPLICA = "ASR replica"
UNATTACHED = "Unattached"
GROUPS = (ATTACHED, RESERVED, ASR_REPLICA, UNATTACHED)

KEEP_PREMIUM = "Keep Premium"

# Managed disk tiers by provisioned size (GiB). P and E tiers share sizes.
_TIER_MAX_GIB: tuple[tuple[int, int], ...] = (
    (1, 4), (2, 8), (3, 16), (4, 32), (6, 64), (10, 128), (15, 256),
    (20, 512), (30, 1024), (40, 2048), (50, 4096), (60, 8192), (70, 16384),
    (80, 32767),
)
TIER_NUMBERS = tuple(number for number, _ in _TIER_MAX_GIB)

# Premium SSD base limits (IOPS, MB/s). Used only when Resource Graph does not
# report a provisioned value for the disk.
PREMIUM_BASE_LIMITS: dict[int, tuple[int, int]] = {
    1: (120, 25), 2: (120, 25), 3: (120, 25), 4: (120, 25), 6: (240, 50),
    10: (500, 100), 15: (1100, 125), 20: (2300, 150), 30: (5000, 200),
    40: (7500, 250), 50: (7500, 250), 60: (16000, 500), 70: (18000, 750),
    80: (20000, 900),
}


def standard_ssd_base_limits(tier: int) -> tuple[int, int]:
    """Standard SSD base (IOPS, MB/s), bursting ignored, per the workbook."""
    if tier >= 80:
        return (6000, 750)
    if tier >= 70:
        return (4000, 600)
    if tier >= 60:
        return (2000, 400)
    return (500, 60)


def tier_for_size(size_gib: Any) -> int | None:
    try:
        size = float(size_gib)
    except (TypeError, ValueError):
        return None
    if math.isnan(size) or size <= 0:
        return None
    for number, maximum in _TIER_MAX_GIB:
        if size <= maximum:
            return number
    return None


_TIER_LABEL = re.compile(r"^\s*[PE](\d{1,2})\s*$", re.IGNORECASE)


def tier_number(label: Any) -> int | None:
    match = _TIER_LABEL.match(str(label or ""))
    if not match:
        return None
    number = int(match.group(1))
    return number if number in TIER_NUMBERS else None


def redundancy_of(sku_name: Any) -> str:
    return "ZRS" if "zrs" in str(sku_name or "").lower() else "LRS"


def standard_sku_name(redundancy: str) -> str:
    return "StandardSSD_ZRS" if redundancy == "ZRS" else "StandardSSD_LRS"


# -- thresholds -------------------------------------------------------------------

_THRESHOLD_ENV: dict[str, tuple[str, type]] = {
    "strong_max_utilization": ("FLUX_DISK_TIER_STRONG_MAX_UTILIZATION", float),
    "review_max_utilization": ("FLUX_DISK_TIER_REVIEW_MAX_UTILIZATION", float),
    "latency_review_ms": ("FLUX_DISK_TIER_LATENCY_REVIEW_MS", float),
    "queue_review_depth": ("FLUX_DISK_TIER_QUEUE_REVIEW_DEPTH", float),
    "window_days": ("FLUX_DISK_TIER_WINDOW_DAYS", int),
    "hours_per_month": ("FLUX_DISK_TIER_HOURS_PER_MONTH", float),
}


@dataclass(frozen=True)
class Thresholds:
    """The workbook's Inputs sheet. Defaults are the workbook's values."""

    strong_max_utilization: float = 0.10
    review_max_utilization: float = 0.25
    latency_review_ms: float = 50.0
    queue_review_depth: float = 2.0
    window_days: int = 30
    hours_per_month: float = 730.0

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Thresholds":
        env = os.environ if environ is None else environ
        values: dict[str, Any] = {}
        for name, (variable, caster) in _THRESHOLD_ENV.items():
            raw = str(env.get(variable, "") or "").strip()
            if not raw:
                continue
            try:
                values[name] = caster(raw)
            except ValueError:
                continue
        try:
            return cls(**values).validated()
        except ValueError:
            # An invalid override must not silently re-sort disks; fall back
            # to the documented defaults as a whole.
            return cls()

    def validated(self) -> "Thresholds":
        if not 0 <= self.strong_max_utilization <= 1:
            raise ValueError("The strong candidate utilisation must be between 0 and 1.")
        if not self.strong_max_utilization <= self.review_max_utilization <= 1:
            raise ValueError(
                "The review utilisation must be between the strong candidate "
                "utilisation and 1."
            )
        if self.latency_review_ms <= 0:
            raise ValueError("The latency review threshold must be positive.")
        if self.queue_review_depth <= 0:
            raise ValueError("The queue depth review threshold must be positive.")
        if not 1 <= self.window_days <= 90:
            raise ValueError("The assessment window must be between 1 and 90 days.")
        if self.hours_per_month <= 0:
            raise ValueError("Hours per month must be positive.")
        return self

    def with_overrides(
        self,
        *,
        strong_max_utilization: float | None = None,
        review_max_utilization: float | None = None,
        latency_review_ms: float | None = None,
        queue_review_depth: float | None = None,
    ) -> "Thresholds":
        changes = {
            key: value
            for key, value in {
                "strong_max_utilization": strong_max_utilization,
                "review_max_utilization": review_max_utilization,
                "latency_review_ms": latency_review_ms,
                "queue_review_depth": queue_review_depth,
            }.items()
            if value is not None
        }
        return replace(self, **changes).validated()

    def as_dict(self) -> dict[str, Any]:
        return {
            "strongMaxUtilization": self.strong_max_utilization,
            "reviewMaxUtilization": self.review_max_utilization,
            "latencyReviewMs": self.latency_review_ms,
            "queueReviewDepth": self.queue_review_depth,
            "windowDays": self.window_days,
            "hoursPerMonth": self.hours_per_month,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> "Thresholds":
        value = value or {}
        default = cls()
        try:
            return cls(
                strong_max_utilization=float(value.get("strongMaxUtilization", default.strong_max_utilization)),
                review_max_utilization=float(value.get("reviewMaxUtilization", default.review_max_utilization)),
                latency_review_ms=float(value.get("latencyReviewMs", default.latency_review_ms)),
                queue_review_depth=float(value.get("queueReviewDepth", default.queue_review_depth)),
                window_days=int(value.get("windowDays", default.window_days)),
                hours_per_month=float(value.get("hoursPerMonth", default.hours_per_month)),
            ).validated()
        except (TypeError, ValueError):
            return default


# -- groups ------------------------------------------------------------------------

# Azure Site Recovery artifacts: replicas end "-ASRReplica" and seed disks
# start "asrseeddisk-". The workbook marks any disk without a VM whose name
# contains "asr" as a replica; Flux Intelligence (api/intelligence.py
# RESOURCE_STATE_QUERY) also treats tags that mention ASR as a replica marker.
# Either counts here, so the replica group matches the workbook's and every
# disk Intelligence withholds from unattached-disk findings is a replica.
def is_asr_artifact(name: Any, tags: Any) -> bool:
    if "asr" in str(name or "").lower():
        return True
    if not tags:
        return False
    text = tags if isinstance(tags, str) else json.dumps(tags, sort_keys=True, default=str)
    return "asr" in text.lower()


def disk_group(disk_state: Any, name: Any, tags: Any) -> str:
    state = str(disk_state or "").strip().lower()
    if state == "attached":
        return ATTACHED
    if state == "reserved":
        return RESERVED
    if is_asr_artifact(name, tags):
        return ASR_REPLICA
    return UNATTACHED


# -- price book --------------------------------------------------------------------


class PriceQuote(NamedTuple):
    """One normalised price: a disk-month price, or a price per 100M operations."""

    amount: float
    currency: str
    meter_id: str
    meter_name: str
    product: str
    unit_of_measure: str
    effective_date: str
    redundancy_fallback: bool = False


# ARM region -> the display names price sheets use. EA price sheets name the
# region geography-first ("US West 3", "EU North"); retail and MCA names read
# "West US 3", "North Europe".
_REGION_ALIASES: dict[str, tuple[str, ...]] = {
    "eastus": ("East US", "US East"),
    "eastus2": ("East US 2", "US East 2"),
    "westus": ("West US", "US West"),
    "westus2": ("West US 2", "US West 2"),
    "westus3": ("West US 3", "US West 3"),
    "centralus": ("Central US", "US Central"),
    "northcentralus": ("North Central US", "US North Central"),
    "southcentralus": ("South Central US", "US South Central"),
    "westcentralus": ("West Central US", "US West Central"),
    "canadacentral": ("Canada Central", "CA Central"),
    "canadaeast": ("Canada East", "CA East"),
    "brazilsouth": ("Brazil South", "BR South"),
    "mexicocentral": ("Mexico Central", "MX Central"),
    "northeurope": ("North Europe", "EU North"),
    "westeurope": ("West Europe", "EU West"),
    "uksouth": ("UK South",),
    "ukwest": ("UK West",),
    "francecentral": ("France Central", "FR Central"),
    "germanywestcentral": ("Germany West Central", "DE West Central"),
    "switzerlandnorth": ("Switzerland North", "CH North"),
    "norwayeast": ("Norway East", "NO East"),
    "swedencentral": ("Sweden Central", "SE Central"),
    "polandcentral": ("Poland Central", "PL Central"),
    "italynorth": ("Italy North", "IT North"),
    "spaincentral": ("Spain Central", "ES Central"),
    "centralindia": ("Central India", "IN Central"),
    "southindia": ("South India", "IN South"),
    "westindia": ("West India", "IN West"),
    "eastasia": ("East Asia", "AP East"),
    "southeastasia": ("Southeast Asia", "AP Southeast"),
    "japaneast": ("Japan East", "JA East"),
    "japanwest": ("Japan West", "JA West"),
    "koreacentral": ("Korea Central", "KR Central"),
    "australiaeast": ("Australia East", "AU East"),
    "australiasoutheast": ("Australia Southeast", "AU Southeast"),
    "southafricanorth": ("South Africa North", "ZA North"),
    "uaenorth": ("UAE North", "AE North"),
    "qatarcentral": ("Qatar Central", "QA Central"),
}


def _tokens(text: Any) -> list[str]:
    return re.findall(r"[a-z0-9]+", str(text or "").lower())


_ALIAS_TOKENS: tuple[tuple[tuple[str, ...], str], ...] = tuple(
    sorted(
        (
            (tuple(_tokens(alias)), arm)
            for arm, aliases in _REGION_ALIASES.items()
            for alias in (*aliases, arm)
        ),
        key=lambda item: -len(item[0]),
    )
)


def region_from_text(text: Any) -> str:
    """ARM region named in free text, longest alias first; "" when none."""
    tokens = _tokens(text)
    for alias, arm in _ALIAS_TOKENS:
        size = len(alias)
        for index in range(len(tokens) - size + 1):
            if tuple(tokens[index : index + size]) != alias:
                continue
            following = tokens[index + size] if index + size < len(tokens) else ""
            if following.isdigit():
                # "US West" inside "US West 7": an unknown numbered region.
                continue
            return arm
    return ""


def _row_region(product: str, meter_name: str) -> str:
    segments = [part for part in re.split(r"\s+-\s+", product) if part.strip()]
    for candidate in (segments[-1] if segments else "", product, meter_name):
        region = region_from_text(candidate)
        if region:
            return region
    return ""


_UNIT = re.compile(
    r"^\s*(\d[\d.,]*)\s*(?:([kmb])(?![a-z]))?\s*/?\s*([a-z]+)?", re.IGNORECASE
)


def unit_block(unit_of_measure: Any) -> tuple[float, str] | None:
    """("1/Month") -> (1, "month"); ("10K") -> (10000, "count")."""
    match = _UNIT.match(str(unit_of_measure or ""))
    if not match:
        return None
    try:
        number = float(match.group(1).replace(",", ""))
    except ValueError:
        return None
    number *= {"k": 1e3, "m": 1e6, "b": 1e9}.get((match.group(2) or "").lower(), 1)
    if number <= 0:
        return None
    word = (match.group(3) or "").lower()
    if word.startswith("month"):
        return number, "month"
    if word.startswith("hour"):
        return number, "hour"
    if word.startswith("day"):
        return number, "day"
    if word in {"", "operation", "operations", "transaction", "transactions", "ops"}:
        return number, "count"
    return None


_DATE_FORMATS = (
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y %I:%M:%S %p",
    "%m/%d/%Y",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d",
)


def _effective_date(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    text = re.sub(r"(Z|[+-]\d{2}:?\d{2})$", "", text)
    text = re.sub(r"\.\d+$", "", text)
    for pattern in _DATE_FORMATS:
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


# SAP Special disk meters ("P40 - SAP Special LRS Disk", "P50 - SAP Special LRS Disk")
# are listed at $0.00 in every region. Their meter names read as ordinary P40/P50 LRS
# prices, and the lower-Premium tie-break then priced every P40 and P50 disk at $0
# (2026-09-13). The offline workbook excluded SAP meters; this restores that.
_EXCLUDED_METERS = re.compile(r"mount|burst|snapshot|reserv|sap\s+special", re.IGNORECASE)


class DiskPriceBook:
    """Premium/Standard SSD disk-month and Standard SSD transaction prices.

    Built from Flux's negotiated price sheet (price_sheet_current, the table
    behind the semantic ``price_sheet`` model), Consumption rows only, each
    normalised by its unit of measure. The region is read from the product
    text because the stored sheet keeps no region column. Several candidate
    prices for one key resolve to the newest effective price that is already
    in force; a remaining tie takes the conservative value (the lower Premium
    price, the higher Standard price). Zero prices are never candidates: they
    are not a billed disk's list price, and one would always win the Premium
    tie. Mixed currencies fail closed: no quote is returned at all.
    """

    def __init__(
        self,
        rows: Iterable[Mapping[str, Any]],
        *,
        hours_per_month: float = 730.0,
        today: date | None = None,
    ):
        self.today = today or date.today()
        disks: dict[tuple[str, str, int, str], list[tuple[date | None, PriceQuote]]] = defaultdict(list)
        operations: dict[tuple[str, str, int | None], list[tuple[date | None, PriceQuote]]] = defaultdict(list)
        currencies: set[str] = set()
        self.unresolved_regions = 0
        for row in rows:
            price_type = str(row.get("price_type") or "").strip().lower()
            if price_type and price_type != "consumption":
                continue
            try:
                price = float(row.get("unit_price"))
            except (TypeError, ValueError):
                continue
            if math.isnan(price) or price <= 0:
                continue
            product = str(row.get("product") or "")
            meter_name = str(row.get("meter_name") or "")
            text = f"{product} {meter_name}".lower()
            if re.search(r"premium\s+ssd\s+v2|ultra", text) or _EXCLUDED_METERS.search(text):
                continue
            if re.search(r"premium\s+ssd", text):
                family = "premium"
            elif re.search(r"standard\s+ssd", text):
                family = "standard"
            else:
                continue
            unit = unit_block(row.get("unit_of_measure"))
            if unit is None:
                continue
            region = _row_region(product, meter_name)
            if not region:
                self.unresolved_regions += 1
                continue
            count, period = unit
            redundancy = "ZRS" if re.search(r"\bzrs\b", text) else "LRS"
            tier_match = re.search(r"\b([PE])(\d{1,2})\b", meter_name, re.IGNORECASE) or re.search(
                r"\b([PE])(\d{1,2})\b", product, re.IGNORECASE
            )
            tier = None
            if tier_match and int(tier_match.group(2)) in TIER_NUMBERS:
                expected = "P" if family == "premium" else "E"
                if tier_match.group(1).upper() == expected:
                    tier = int(tier_match.group(2))
            currency = str(row.get("currency") or "").strip().upper()
            effective = _effective_date(row.get("effective_date"))
            is_operations = bool(re.search(r"operation|transaction", text))

            def quote(amount: float) -> PriceQuote:
                return PriceQuote(
                    amount=amount,
                    currency=currency,
                    meter_id=str(row.get("meter_id") or ""),
                    meter_name=meter_name,
                    product=product,
                    unit_of_measure=str(row.get("unit_of_measure") or ""),
                    effective_date=str(row.get("effective_date") or ""),
                )

            if is_operations:
                if family != "standard" or period != "count":
                    continue
                operations[(region, redundancy, tier)].append(
                    (effective, quote(price / count * OPERATIONS_PRICE_BLOCK))
                )
            else:
                if tier is None or period == "count":
                    continue
                factor = {
                    "month": 1.0,
                    "hour": hours_per_month,
                    "day": hours_per_month / 24,
                }[period]
                disks[(region, family, tier, redundancy)].append(
                    (effective, quote(price / count * factor))
                )
            currencies.add(currency)

        self.currencies = sorted(currencies)
        if not currencies:
            self.status = "empty"
        elif len(currencies) > 1:
            self.status = "mixed_currency"
        else:
            self.status = "ok"
        self.currency = self.currencies[0] if self.status == "ok" else ""
        usable = self.status == "ok"
        self._disks = (
            {
                key: self._select(values, prefer_high=key[1] == "standard")
                for key, values in disks.items()
            }
            if usable
            else {}
        )
        self._operations = (
            {key: self._select(values, prefer_high=True) for key, values in operations.items()}
            if usable
            else {}
        )

    def _select(
        self, candidates: list[tuple[date | None, PriceQuote]], *, prefer_high: bool
    ) -> PriceQuote:
        in_force = [item for item in candidates if item[0] is None or item[0] <= self.today]
        pool = in_force or candidates
        newest = max((item[0] or date.min) for item in pool)
        tied = [item[1] for item in pool if (item[0] or date.min) == newest]
        chosen = max if prefer_high else min
        return chosen(tied, key=lambda item: item.amount)

    def disk_monthly(
        self, region: str, family: str, tier: int, redundancy: str
    ) -> PriceQuote | None:
        quote = self._disks.get((region, family, tier, redundancy))
        if quote is None and redundancy == "ZRS":
            fallback = self._disks.get((region, family, tier, "LRS"))
            if fallback is not None:
                return fallback._replace(redundancy_fallback=True)
        return quote

    def operations_per_100m(
        self, region: str, redundancy: str, tier: int | None
    ) -> PriceQuote | None:
        for key in (
            (region, redundancy, tier),
            (region, redundancy, None),
            (region, "LRS", tier),
            (region, "LRS", None),
        ):
            quote = self._operations.get(key)
            if quote is not None:
                return quote if key[1] == redundancy else quote._replace(redundancy_fallback=True)
        return None

    def diagnostics(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "currency": self.currency,
            "currencies": self.currencies,
            "diskPrices": len(self._disks),
            "operationPrices": len(self._operations),
            "unresolvedRegions": self.unresolved_regions,
        }


# -- records -----------------------------------------------------------------------

_STAT_KEYS = (
    "readIopsAvg", "writeIopsAvg", "readIopsP95", "writeIopsP95",
    "readIopsMax", "writeIopsMax", "readMbpsAvg", "writeMbpsAvg",
    "readMbpsP95", "writeMbpsP95", "readMbpsMax", "writeMbpsMax",
    "latencyP95", "latencySpikeP95", "queueP95", "queueSpikeP95",
)


def _number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def build_record(
    disk: Mapping[str, Any],
    stats: Mapping[str, Any] | None,
    prices: DiskPriceBook | None,
    *,
    window_start: Any,
    window_end: Any,
    window_days: int,
    hours_per_month: float,
) -> dict[str, Any]:
    """Join one disk's inventory, window statistics and prices (the inputs)."""
    stats = stats or {}
    size_tier = tier_for_size(disk.get("sizeGib"))
    configured_tier = tier_number(disk.get("tier"))
    tiers = [tier for tier in (size_tier, configured_tier) if tier is not None]
    premium_tier = max(tiers) if tiers else None
    redundancy = redundancy_of(disk.get("skuName"))
    group = disk.get("group") or disk_group(
        disk.get("diskState"), disk.get("name"), disk.get("tags")
    )
    provisioned_iops = _number(disk.get("provisionedIops"))
    provisioned_mbps = _number(disk.get("provisionedMbps"))
    provisioned_source = "resource_graph"
    if (not provisioned_iops or not provisioned_mbps) and premium_tier in PREMIUM_BASE_LIMITS:
        base_iops, base_mbps = PREMIUM_BASE_LIMITS[premium_tier]
        provisioned_iops = provisioned_iops or float(base_iops)
        provisioned_mbps = provisioned_mbps or float(base_mbps)
        provisioned_source = "tier_base_limits"
    lun = disk.get("lun")
    record: dict[str, Any] = {
        "diskId": str(disk.get("diskId") or "").lower(),
        "diskName": str(disk.get("name") or ""),
        "vmId": str(disk.get("vmId") or "").lower(),
        "vmName": str(disk.get("vmName") or ""),
        "lun": None if lun is None else str(lun),
        "isOsDisk": bool(disk.get("isOsDisk")),
        "subscriptionId": str(disk.get("subscriptionId") or "").lower(),
        "subscriptionName": str(disk.get("subscriptionName") or ""),
        "resourceGroup": str(disk.get("resourceGroup") or ""),
        "region": str(disk.get("region") or "").lower(),
        "skuName": str(disk.get("skuName") or ""),
        "redundancy": redundancy,
        "sizeGib": _number(disk.get("sizeGib")),
        "sizeTier": size_tier,
        "performanceTier": configured_tier,
        "premiumTier": premium_tier,
        "standardTier": size_tier,
        "provisionedIops": provisioned_iops,
        "provisionedMbps": provisioned_mbps,
        "provisionedSource": provisioned_source,
        "diskState": str(disk.get("diskState") or ""),
        "burstingEnabled": bool(disk.get("burstingEnabled")),
        "group": group,
        "windowStart": _iso(window_start),
        "windowEnd": _iso(window_end),
        "windowDays": int(window_days),
        "windowHours": int(window_days) * 24,
        "hoursPerMonth": float(hours_per_month),
        "hours": int(stats.get("hours") or 0),
        "latencyHours": int(stats.get("latencyHours") or 0),
    }
    for key in _STAT_KEYS:
        record[key] = _number(stats.get(key))

    premium = standard = operations = None
    if prices is not None and premium_tier is not None and size_tier is not None:
        region = record["region"]
        premium = prices.disk_monthly(region, "premium", premium_tier, redundancy)
        standard = prices.disk_monthly(region, "standard", size_tier, redundancy)
        operations = prices.operations_per_100m(region, redundancy, size_tier)
    if premium and standard and premium.amount <= standard.amount:
        # A Premium price at or below the same disk's Standard price is a price-sheet
        # error, not a finding: treat it as missing so neither a saving nor "Keep
        # Premium" is claimed from it.
        premium = None
    record["premiumMonthlyPrice"] = round(premium.amount, 4) if premium else None
    record["standardMonthlyPrice"] = round(standard.amount, 4) if standard else None
    record["operationsPricePer100M"] = round(operations.amount, 4) if operations else None
    record["currency"] = next(
        (quote.currency for quote in (premium, standard, operations) if quote and quote.currency),
        prices.currency if prices is not None else "",
    )
    record["priceFallback"] = any(
        quote.redundancy_fallback for quote in (premium, standard) if quote
    )
    record["standardMeterId"] = standard.meter_id if standard else ""
    record["standardMeterName"] = standard.meter_name if standard else ""
    record["standardProduct"] = standard.product if standard else ""
    record["standardEffectiveDate"] = standard.effective_date if standard else ""
    missing = [
        label
        for label, quote in (
            (f"Premium SSD P{premium_tier}", premium),
            (f"Standard SSD E{size_tier}", standard),
            ("Standard SSD transactions", operations),
        )
        if quote is None
    ]
    record["priceMissing"] = missing
    return record


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _sum_present(*values: float | None) -> float | None:
    present = [value for value in values if value is not None]
    return sum(present) if present else None


def _money(value: float) -> str:
    return f"${value:,.2f}"


_NO_METRIC_REASONS = {
    ASR_REPLICA: "ASR replica - the tier applies to the VM after failover",
    RESERVED: "VM deallocated all window",
    UNATTACHED: "no VM attached",
    ATTACHED: "Azure Monitor returned no data for the disk",
}

_GROUP_GUIDANCE = {
    ATTACHED: (
        "Changing tier needs the VM deallocated (a short outage) and moves a "
        "single-instance VM SLA from 99.9% to 99.5%."
    ),
    RESERVED: (
        "The VM is deallocated, so the tier can change before it next starts; "
        "confirm the VM is still needed."
    ),
    ASR_REPLICA: (
        "DR decision: set the replica disk type in the Azure Site Recovery "
        "replication settings, not on the disk. The tier decides the VM's "
        "performance after failover."
    ),
    UNATTACHED: (
        "No VM is attached: deleting the disk saves the full Premium price "
        "instead of the tier difference."
    ),
}


def evaluate(record: Mapping[str, Any], thresholds: Thresholds) -> dict[str, Any]:
    """Derive the workbook's calculated columns for one record."""
    result = dict(record)
    p95_iops = _sum_present(record.get("readIopsP95"), record.get("writeIopsP95"))
    p95_mbps = _sum_present(record.get("readMbpsP95"), record.get("writeMbpsP95"))
    provisioned_iops = record.get("provisionedIops")
    provisioned_mbps = record.get("provisionedMbps")
    iops_util = p95_iops / provisioned_iops if p95_iops is not None and provisioned_iops else None
    mbps_util = p95_mbps / provisioned_mbps if p95_mbps is not None and provisioned_mbps else None
    utilizations = [value for value in (iops_util, mbps_util) if value is not None]
    peak_util = max(utilizations) if utilizations else None
    latency = record.get("latencyP95")
    queue = record.get("queueP95")
    if peak_util is None:
        status = NO_METRICS
    elif (latency or 0) > thresholds.latency_review_ms or (queue or 0) > thresholds.queue_review_depth:
        status = LATENCY_REVIEW
    elif peak_util <= thresholds.strong_max_utilization:
        status = STRONG_CANDIDATE
    elif peak_util <= thresholds.review_max_utilization:
        status = REVIEW
    else:
        status = KEEP_VALIDATE
    result.update(
        {
            "p95TotalIops": p95_iops,
            "p95TotalMbps": p95_mbps,
            "iopsUtilization": iops_util,
            "throughputUtilization": mbps_util,
            "headroom": 1 - peak_util if peak_util is not None else None,
            "status": status,
        }
    )

    group = record.get("group") or UNATTACHED
    premium_tier = record.get("premiumTier")
    standard_tier = record.get("standardTier")
    redundancy = record.get("redundancy") or "LRS"
    standard_sku = standard_sku_name(redundancy)
    fits: bool | None = None
    proposed = ""
    monthly: float | None = None
    transactions: float | None = None
    if standard_tier is None or premium_tier is None:
        rationale = "Draft: the disk size is outside the Standard SSD tiers; no tier-down is proposed."
    else:
        limit_iops, limit_mbps = standard_ssd_base_limits(standard_tier)
        fits = (p95_iops is None or p95_iops <= limit_iops) and (
            p95_mbps is None or p95_mbps <= limit_mbps
        )
        premium = record.get("premiumMonthlyPrice")
        standard = record.get("standardMonthlyPrice")
        per_100m = record.get("operationsPricePer100M")
        if not fits:
            proposed = KEEP_PREMIUM
            rationale = (
                f"Draft: keep Premium - P95 {p95_iops or 0:,.0f} IOPS / "
                f"{p95_mbps or 0:,.1f} MB/s exceeds E{standard_tier} base limit "
                f"{limit_iops:,} IOPS / {limit_mbps:,} MB/s."
            )
        elif premium is None or standard is None or per_100m is None:
            proposed = f"{standard_sku} E{standard_tier}"
            rationale = (
                f"Draft: fits E{standard_tier} ({limit_iops:,} / {limit_mbps:,}), but the "
                f"price sheet has no usable price for {', '.join(record.get('priceMissing') or ['this disk'])} "
                f"in {record.get('region') or 'this region'}; no saving is claimed."
            )
        else:
            average_iops = (record.get("readIopsAvg") or 0) + (record.get("writeIopsAvg") or 0)
            hours_per_month = float(record.get("hoursPerMonth") or thresholds.hours_per_month)
            transactions = (
                average_iops * hours_per_month * SECONDS_PER_HOUR * per_100m / OPERATIONS_PRICE_BLOCK
            )
            tier_saving = premium - standard
            net = round(tier_saving - transactions, 2)
            if net <= 0:
                proposed = KEEP_PREMIUM
                rationale = (
                    f"Draft: keep Premium - est. Standard SSD transactions "
                    f"{_money(transactions)}/mo exceed the {_money(tier_saving)} tier saving."
                )
            else:
                proposed = f"{standard_sku} E{standard_tier}"
                monthly = net
                prices_text = (
                    f"P{premium_tier} {_money(premium)} -> E{standard_tier} {_money(standard)}"
                )
                if status == NO_METRICS:
                    rationale = (
                        f"Draft: no I/O metrics in the window ({_NO_METRIC_REASONS.get(group, 'no data')}); "
                        f"switching saves the tier difference. {prices_text} less est. "
                        f"transactions {_money(transactions)} = {_money(net)}/mo."
                    )
                else:
                    rationale = (
                        f"Draft: P95 {p95_iops or 0:,.0f} IOPS / {p95_mbps or 0:,.1f} MB/s fits "
                        f"E{standard_tier} ({limit_iops:,} / {limit_mbps:,}). {prices_text}, less "
                        f"est. transactions {_money(transactions)} = {_money(net)}/mo."
                    )

    notes = [
        f"Azure Monitor platform metrics (Composite Disk ops & bytes/sec), PT5M, "
        f"{record.get('windowDays')} d",
        f"ARG state {record.get('diskState') or 'unknown'}",
        " / ".join(
            part
            for part in (
                record.get("subscriptionName") or record.get("subscriptionId"),
                record.get("resourceGroup"),
                record.get("region"),
            )
            if part
        ),
    ]
    if record.get("latencyHours"):
        notes.append(
            "latency is Azure combined read+write per LUN; spike P95 "
            f"{record.get('latencySpikeP95') or 0:.1f} ms, queue spike P95 "
            f"{record.get('queueSpikeP95') or 0:.2f}"
        )
    elif group == ATTACHED and record.get("hours"):
        notes.append("latency and queue depth were not returned for this LUN; guardrail not evaluated")
    if record.get("priceFallback"):
        notes.append("ZRS disk priced at LRS rates")
    if record.get("burstingEnabled"):
        notes.append("on-demand bursting enabled")
    if record.get("performanceTier") and record.get("sizeTier") and record["performanceTier"] > record["sizeTier"]:
        notes.append(
            f"performance tier P{record['performanceTier']} set above size tier P{record['sizeTier']}"
        )
    if str(record.get("diskState") or "").lower().startswith("activesas"):
        notes.append("SAS export active; a tier change is blocked until it ends")
    window_hours = int(record.get("windowHours") or 0)
    hours = int(record.get("hours") or 0)
    if hours and window_hours and hours < window_hours / 2:
        notes.append(f"partial window: {hours} of {window_hours} hours")
    if record.get("provisionedSource") == "tier_base_limits":
        notes.append("provisioned limits from the Premium tier base, not Resource Graph")

    eligible = bool(
        monthly
        and monthly > 0
        and (
            (group in (ATTACHED, RESERVED) and status in (STRONG_CANDIDATE, REVIEW))
            or (group == RESERVED and status == NO_METRICS)
            or (group == ASR_REPLICA and status in (STRONG_CANDIDATE, REVIEW, NO_METRICS))
        )
    )
    confidence = (
        "High" if status == STRONG_CANDIDATE else "Medium" if status == REVIEW else "Review"
    )
    current_sku = f"{record.get('skuName') or 'Premium'} P{premium_tier}" if premium_tier else str(record.get("skuName") or "")
    recommended_sku = proposed if proposed and proposed != KEEP_PREMIUM else ""
    result.update(
        {
            "fitsStandardTier": fits,
            "proposedTier": proposed,
            "estimatedTransactionsMonthly": round(transactions, 2) if transactions is not None else None,
            "monthlySavings": monthly,
            "annualSavings": round(monthly * 12, 2) if monthly is not None else None,
            "rationale": rationale,
            "notes": " | ".join(part for part in notes if part),
            "opportunityEligible": eligible,
            "confidence": confidence,
            "currentSku": current_sku,
            "recommendedSku": recommended_sku,
            "title": (
                f"{record.get('diskName')}: Premium SSD P{premium_tier} to Standard SSD E{standard_tier}"
                if premium_tier and standard_tier
                else str(record.get("diskName") or "")
            ),
            "reason": f"{status}. {rationale} {_GROUP_GUIDANCE.get(group, '')}".strip(),
            "methodVersion": METHOD_VERSION,
        }
    )
    return result


def sort_records(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        (dict(item) for item in records),
        key=lambda item: (
            item.get("monthlySavings") is None,
            -(item.get("monthlySavings") or 0),
            str(item.get("diskName") or ""),
        ),
    )


def summarize(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The Savings Summary sheet: status x group matrix plus the headline."""
    matrix = {
        status: {group: {"disks": 0, "annualSavings": 0.0} for group in GROUPS}
        for status in STATUSES
    }
    saving_disks = 0
    for record in records:
        if (record.get("annualSavings") or 0) > 0:
            saving_disks += 1
        status = record.get("status") if record.get("status") in STATUSES else NO_METRICS
        group = record.get("group") if record.get("group") in GROUPS else UNATTACHED
        cell = matrix[status][group]
        cell["disks"] += 1
        if record.get("annualSavings") is not None:
            cell["annualSavings"] += float(record["annualSavings"])

    def cell(status: str, group: str) -> dict[str, float]:
        return matrix[status][group]

    def combine(*cells: Mapping[str, float]) -> dict[str, Any]:
        annual = round(sum(item["annualSavings"] for item in cells), 2)
        return {
            "disks": int(sum(item["disks"] for item in cells)),
            "annualSavings": annual,
            "monthlySavings": round(annual / 12, 2),
        }

    rows = []
    for status in STATUSES:
        rows.append(
            {
                "status": status,
                "groups": {
                    group: {
                        "disks": matrix[status][group]["disks"],
                        "annualSavings": round(matrix[status][group]["annualSavings"], 2),
                    }
                    for group in GROUPS
                },
                "total": combine(*(matrix[status][group] for group in GROUPS)),
            }
        )
    totals = {
        group: combine(*(matrix[status][group] for status in STATUSES)) for group in GROUPS
    }
    everything = combine(*(matrix[status][group] for status in STATUSES for group in GROUPS))
    switch_attached = combine(cell(STRONG_CANDIDATE, ATTACHED))
    # The workbook's "disks on deallocated VMs" line is =E6+E10: Strong
    # Candidate plus no-metrics disks in the Reserved group.
    switch_deallocated = combine(cell(STRONG_CANDIDATE, RESERVED), cell(NO_METRICS, RESERVED))
    headline = {
        "switchNowAttached": switch_attached,
        "switchNowDeallocated": switch_deallocated,
        "switchNow": combine(
            cell(STRONG_CANDIDATE, ATTACHED),
            cell(STRONG_CANDIDATE, RESERVED),
            cell(NO_METRICS, RESERVED),
        ),
        "reviewAttached": combine(cell(REVIEW, ATTACHED)),
        "asrDecision": totals[ASR_REPLICA],
        "unattached": totals[UNATTACHED],
        # "Everything that fits and nets a saving": count only the disks that do.
        "potential": {**everything, "disks": saving_disks},
    }
    return {
        "statuses": list(STATUSES),
        "groups": list(GROUPS),
        "matrix": rows,
        "groupTotals": totals,
        "total": everything,
        "headline": headline,
    }
