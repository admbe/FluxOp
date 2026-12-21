"""Governed 1-year and 3-year reservation estimates for VM SKUs.

Ask Flux may not compute commitment economics itself (system prompt rule
18): reserved cost comes from this module, which reads the governed retail
price snapshots (Azure Retail Prices API, ``retail_prices_current``) and
amortizes each term exactly as ``api/pricing.py`` and the commitment
optimizer do. The 3-year meter lives in ``raw_json`` (``reservation3Year``)
because ``retail_price_snapshots`` carries an ART index and is never altered.

Bounded to ``ITEM_LIMIT`` SKU/region pairs per call.
"""

from __future__ import annotations

from typing import Any

ITEM_LIMIT = 20
MONTHS_1Y = 12
MONTHS_3Y = 36


def _number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _round(value: float | None, digits: int = 2) -> float | None:
    return round(value, digits) if value is not None else None


def normalize_items(raw_items: Any, default_region: str = "") -> list[dict[str, Any]]:
    """Validate the tool's ``items`` argument into (sku, region, quantity).

    Raises ValueError with a correctable message: an empty list, a missing
    SKU or region, a non-positive quantity, or more than ITEM_LIMIT items.
    """
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError(
            "items is required: a list of {sku, region, quantity} objects, "
            f"at most {ITEM_LIMIT} per call."
        )
    if len(raw_items) > ITEM_LIMIT:
        raise ValueError(
            f"At most {ITEM_LIMIT} SKU/region items per call; {len(raw_items)} "
            "were given. Split the request."
        )
    items: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_items, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"items[{index}] must be an object with sku and region.")
        sku = str(raw.get("sku") or raw.get("targetSku") or "").strip()
        region = str(raw.get("region") or default_region or "").strip().lower()
        if not sku:
            raise ValueError(f"items[{index}] needs a sku (for example Standard_D4s_v5).")
        if not region:
            raise ValueError(
                f"items[{index}] needs a region (the VM's own region, for example westus3)."
            )
        quantity_raw = raw.get("quantity", 1)
        try:
            quantity = int(quantity_raw if quantity_raw is not None else 1)
        except (TypeError, ValueError) as error:
            raise ValueError(f"items[{index}].quantity must be a whole number.") from error
        if quantity < 1 or quantity > 10_000:
            raise ValueError(f"items[{index}].quantity must be between 1 and 10000.")
        items.append({
            "sku": sku,
            "region": region,
            "quantity": quantity,
            "priceProfile": str(raw.get("priceProfile") or "").strip().lower(),
            "label": str(raw.get("label") or raw.get("name") or "")[:120],
        })
    return items


def _price_rows(database: Any, items: list[dict[str, Any]]) -> list[tuple]:
    pairs = sorted({(item["region"], item["sku"].lower()) for item in items})
    if not pairs:
        return []
    predicate = " OR ".join(
        "(lower(arm_region_name) = ? AND lower(arm_sku_name) = ?)" for _ in pairs
    )
    params: list[Any] = [value for pair in pairs for value in pair]
    with database.connect(read_only=True) as db:
        return db.execute(
            f"""
            SELECT lower(arm_region_name), arm_sku_name, price_profile, currency,
                   hourly_price, monthly_price, monthly_compute_price,
                   monthly_license_price, monthly_ri_1y, ri_1y_upfront,
                   monthly_sp_1y, hours_per_month, observed_at,
                   TRY_CAST(
                       json_extract_string(raw_json, '$.reservation3Year.retailPrice')
                       AS DOUBLE
                   ),
                   json_extract_string(raw_json, '$.reservation3Year.reservationTerm'),
                   meter_name, product_name
            FROM retail_prices_current
            WHERE {predicate}
            ORDER BY arm_sku_name, price_profile, currency
            """,
            params,
        ).fetchall()


def _estimate_row(row: tuple, quantity: int) -> dict[str, Any]:
    hourly = _number(row[4])
    payg_monthly = _number(row[5])
    license_monthly = _number(row[7])
    ri_1y_monthly = _number(row[8])
    ri_1y_upfront = _number(row[9])
    sp_1y_monthly = _number(row[10])
    hours_per_month = _number(row[11]) or 730.0
    ri_3y_upfront = _number(row[13])
    # Amortized like monthly_ri_1y in api/pricing.py: the term's upfront
    # price over its months plus the license component, which a reservation
    # never covers. A missing license figure means the compute/license split
    # was ambiguous, so the amortized figure is upfront-only and says so.
    license_known = license_monthly is not None
    ri_3y_monthly = (
        ri_3y_upfront / MONTHS_3Y + (license_monthly or 0.0)
        if ri_3y_upfront is not None else None
    )
    three_year_payg = payg_monthly * MONTHS_3Y if payg_monthly is not None else None
    three_year_ri_3y = (
        ri_3y_upfront + (license_monthly or 0.0) * MONTHS_3Y
        if ri_3y_upfront is not None else None
    )
    three_year_ri_1y_renewed = (
        ri_1y_upfront * 3 + (license_monthly or 0.0) * MONTHS_3Y
        if ri_1y_upfront is not None else None
    )

    def scaled(value: float | None) -> float | None:
        return _round(value * quantity) if value is not None else None

    savings_percent = (
        _round((three_year_payg - three_year_ri_3y) / three_year_payg * 100, 1)
        if three_year_payg and three_year_ri_3y is not None else None
    )
    return {
        "sku": row[1],
        "region": row[0],
        "priceProfile": row[2] or "",
        "currency": (row[3] or "").upper(),
        "quantity": quantity,
        "status": "priced" if ri_3y_upfront is not None else "no_3_year_rate",
        "hoursPerMonth": hours_per_month,
        "perUnit": {
            "paygHourly": _round(hourly, 6),
            "paygMonthly": _round(payg_monthly),
            "licenseMonthly": _round(license_monthly),
            "ri1YearUpfront": _round(ri_1y_upfront),
            "ri1YearMonthlyAmortized": _round(ri_1y_monthly),
            "ri3YearUpfront": _round(ri_3y_upfront),
            "ri3YearMonthlyAmortized": _round(ri_3y_monthly),
            "savingsPlan1YearMonthly": _round(sp_1y_monthly),
        },
        "threeYearTotal": {
            "payg": scaled(three_year_payg),
            "ri3Year": scaled(three_year_ri_3y),
            "ri1YearRenewedThreeTimes": scaled(three_year_ri_1y_renewed),
            "ri3YearSavingsVsPayg": (
                scaled(three_year_payg - three_year_ri_3y)
                if three_year_payg is not None and three_year_ri_3y is not None
                else None
            ),
            "ri3YearSavingsVsPaygPercent": savings_percent,
        },
        "reservationTerm3Year": row[14] or "",
        "meterName": row[15] or "",
        "productName": row[16] or "",
        "priceObservedAt": row[12].isoformat() if row[12] else None,
        "licenseComponentIncluded": license_known,
        "note": (
            "Amortized reservation figures add the OS license component, "
            "which a reservation never covers."
            if license_known and (license_monthly or 0) > 0
            else (
                "The compute/license split was ambiguous for this meter, so "
                "amortized reservation figures cover compute only."
                if not license_known else ""
            )
        ),
    }


def vm_commitment_estimate(
    database: Any,
    raw_items: Any,
    *,
    default_region: str = "",
) -> dict[str, Any]:
    """Reserved-instance estimates for up to ITEM_LIMIT SKU/region pairs.

    Returns one estimate per (sku, region, priceProfile) found in the
    governed retail price snapshot, an ``unpriced`` list for pairs with no
    matched price, and lineage stating that these are list prices.
    """
    items = normalize_items(raw_items, default_region)
    rows = _price_rows(database, items)
    by_pair: dict[tuple[str, str], list[tuple]] = {}
    for row in rows:
        by_pair.setdefault((row[0], str(row[1]).lower()), []).append(row)
    estimates: list[dict[str, Any]] = []
    unpriced: list[dict[str, Any]] = []
    for item in items:
        candidates = by_pair.get((item["region"], item["sku"].lower()), [])
        if item["priceProfile"]:
            candidates = [
                row for row in candidates
                if str(row[2] or "").lower() == item["priceProfile"]
            ]
        if not candidates:
            unpriced.append({
                "sku": item["sku"],
                "region": item["region"],
                "label": item["label"],
                "reason": (
                    "No governed retail price snapshot for this SKU in this "
                    "region" + (
                        f" with price profile {item['priceProfile']}"
                        if item["priceProfile"] else ""
                    ) + ". Retail prices are collected for SKUs present in "
                    "inventory or recommended by Advisor; the retail price "
                    "sync may not have run for it yet."
                ),
            })
            continue
        for row in candidates:
            estimate = _estimate_row(row, item["quantity"])
            if item["label"]:
                estimate["label"] = item["label"]
            estimates.append(estimate)
    currencies = sorted({item["currency"] for item in estimates if item["currency"]})
    limitations = []
    if unpriced:
        limitations.append(
            f"{len(unpriced)} SKU/region pair(s) have no governed retail price "
            "and are not estimated: "
            + ", ".join(f"{item['sku']} in {item['region']}" for item in unpriced)
            + "."
        )
    missing_3y = [
        f"{item['sku']} in {item['region']}"
        for item in estimates if item["status"] == "no_3_year_rate"
    ]
    if missing_3y:
        limitations.append(
            "No unambiguous 3-year reservation meter was returned for: "
            + ", ".join(missing_3y) + "; only pay-as-you-go and 1-year "
            "figures are available there."
        )
    if len(currencies) > 1:
        limitations.append(
            "Estimates span more than one currency; do not add them together."
        )
    return {
        "items": estimates,
        "returned": len(estimates),
        "unpriced": unpriced,
        "currencies": currencies,
        "assumptions": {
            "basis": (
                "Azure Retail Prices API list prices (pay-as-you-go and "
                "reservation meters) from the governed retail price snapshot; "
                "not negotiated, EA, CSP, or invoiced rates."
            ),
            "amortization": (
                "Reservation upfront price divided by the term in months, "
                "plus the OS license component per month where Azure prices "
                "it separately. threeYearTotal.payg is the monthly list price "
                "times 36; ri1YearRenewedThreeTimes assumes today's 1-year "
                "price three times."
            ),
            "hoursPerMonth": estimates[0]["hoursPerMonth"] if estimates else None,
            "excludes": (
                "Disks, networking, backup, licenses priced outside the VM "
                "meter, reservation utilization below 100%, and price changes "
                "over the term."
            ),
        },
        "lineage": (
            "retail_prices_current (latest matched snapshot per region, SKU, "
            "price profile, and currency); 3-year meter read from "
            "raw_json.reservation3Year."
        ),
        "limitations": limitations,
    }
