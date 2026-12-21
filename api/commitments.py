"""Commitment inventory, utilization, and recommendations.

Closes the loop the right-sizing plan opens: the plan decides what to buy,
this feed shows whether what was bought is being used. ARM surfaces:

- ``Microsoft.Capacity/reservations`` lists every reservation the caller
  can see, including 1/7/30-day utilization aggregates. The App Service
  identity needs the **Reservations Reader** role at the tenant capacity
  scope (``/providers/Microsoft.Capacity``); until granted, the fetch
  reports exactly that instead of failing the job.
- ``Microsoft.Consumption/reservationRecommendations`` per subscription
  works with the Reader access the identity already has.
- ``Microsoft.BillingBenefits/savingsPlanOrders`` inventories Savings Plan
  commitments (hourly commitment, term, scope, utilization). Needs the
  **Savings plan reader** role at ``/providers/Microsoft.BillingBenefits``
  (Reservations Reader does not cover savings plans). A tenant that has not
  granted it is treated as *not configured* for savings plans: the inventory
  is empty, a note says so, and the job does not fail on it.
- ``Microsoft.CostManagement/benefitRecommendations`` per subscription
  returns the Savings Plan recommendation for a look-back period and term
  (one per term queried). A subscription the API answers 404 for simply has
  no savings-plan offer; that is recorded as a note, not an error.
- ``generateBenefitUtilizationSummariesReport`` (Cost Management) reports
  realized benefit utilization for reconciliation. It is asynchronous: the
  POST returns a Location header polled until the report is ready.
"""

from __future__ import annotations

from http.client import HTTPException
import json
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

RESERVATIONS_URL = (
    "{endpoint}/providers/Microsoft.Capacity/reservations"
    "?api-version=2022-11-01"
)
RECOMMENDATIONS_URL = (
    "{endpoint}/subscriptions/{subscription}/providers"
    "/Microsoft.Consumption/reservationRecommendations"
    "?api-version=2024-08-01"
)
SAVINGS_PLAN_ORDERS_URL = (
    "{endpoint}/providers/Microsoft.BillingBenefits/savingsPlanOrders"
    "?api-version=2024-11-01"
)
# ``Microsoft.CostManagement/recommendations`` does not exist as a resource
# type (ARM answers 404 on every subscription); the Savings Plan feed is
# ``benefitRecommendations``. One item per (scope, lookBackPeriod, term), so
# the terms are queried one at a time; ``$expand`` adds the candidate ladder
# and the hourly on-demand charges the recommendation was computed from.
BENEFIT_RECOMMENDATIONS_URL = (
    "{endpoint}/subscriptions/{subscription}/providers"
    "/Microsoft.CostManagement/benefitRecommendations"
    "?api-version=2024-08-01&$filter={filter}&$expand={expand}"
)
BENEFIT_RECOMMENDATION_LOOK_BACK = "Last30Days"
BENEFIT_RECOMMENDATION_TERMS = ("P1Y", "P3Y")
BENEFIT_RECOMMENDATION_EXPAND = "properties/usage,properties/allRecommendationDetails"


def benefit_recommendations_url(
    endpoint: str, subscription_id: str, look_back: str, term: str
) -> str:
    """The per-subscription benefitRecommendations URL, safe for http.client.

    The OData ``$filter`` has spaces; http.client refuses any URL with a
    control character or space (``InvalidURL``), so the query values are
    percent-encoded here. ``'`` and ``/`` are legal in a query and are kept
    readable.
    """
    filter_value = quote(
        f"properties/lookBackPeriod eq '{look_back}' AND properties/term eq '{term}'",
        safe="/'",
    )
    return BENEFIT_RECOMMENDATIONS_URL.format(
        endpoint=endpoint.rstrip("/"),
        subscription=subscription_id,
        filter=filter_value,
        expand=quote(BENEFIT_RECOMMENDATION_EXPAND, safe="/,"),
    )
BENEFIT_UTILIZATION_REPORT_URL = (
    "{endpoint}/subscriptions/{subscription}/providers"
    "/Microsoft.CostManagement/generateBenefitUtilizationSummariesReport"
    "?api-version=2024-08-01"
)
BENEFIT_UTILIZATION_POLL_SECONDS = 20
BENEFIT_UTILIZATION_MAX_POLLS = 15

RESERVATIONS_READER_HINT = (
    "Grant the application identity the 'Reservations Reader' role at "
    "scope /providers/Microsoft.Capacity to inventory reservations "
    "(az role assignment create --role 'Reservations Reader' "
    "--scope /providers/Microsoft.Capacity --assignee <principal-id>)."
)
SAVINGS_PLAN_READER_HINT = (
    "Grant the application identity the 'Savings plan reader' role at "
    "scope /providers/Microsoft.BillingBenefits to inventory savings plans "
    "(az role assignment create --role 'Savings plan reader' "
    "--scope /providers/Microsoft.BillingBenefits --assignee <principal-id>); "
    "Reservations Reader does not cover savings plans."
)
# http.client raises these for a malformed URL or a broken response before
# urllib can wrap them in URLError; a feed must record them, not crash the job.
_TRANSPORT_ERRORS = (URLError, HTTPException, TimeoutError, json.JSONDecodeError)


def _get_json(url: str, token: str, timeout_seconds: int) -> dict[str, Any]:
    request = Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
    )
    with urlopen(request, timeout=timeout_seconds) as response:
        return json.loads(response.read().decode("utf-8"))


def _paged(url: str, token: str, timeout_seconds: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    next_url: str | None = url
    while next_url:
        payload = _get_json(next_url, token, timeout_seconds)
        rows.extend(payload.get("value") or [])
        next_url = payload.get("nextLink")
    return rows


def _http_error_message(error: HTTPError) -> str:
    detail = error.read().decode("utf-8", errors="replace")
    try:
        parsed = json.loads(detail)
        message = str(
            (parsed.get("error") or {}).get("message") or detail
        )
    except json.JSONDecodeError:
        message = detail
    return f"HTTP {error.code}: {message[:400]}"


def _utilization(properties: dict[str, Any]) -> dict[int, float | None]:
    aggregates = (properties.get("utilization") or {}).get("aggregates") or []
    values: dict[int, float | None] = {1: None, 7: None, 30: None}
    for aggregate in aggregates:
        try:
            grain = int(float(aggregate.get("grain")))
        except (TypeError, ValueError):
            continue
        if grain in values and aggregate.get("value") is not None:
            values[grain] = float(aggregate["value"])
    return values


def normalize_reservation(item: dict[str, Any]) -> dict[str, Any]:
    properties = item.get("properties") or {}
    utilization = _utilization(properties)
    identifier = str(item.get("id") or "")
    order_id = identifier.split("/reservations/")[0].rsplit("/", 1)[-1] if (
        "/reservationOrders/" in identifier
    ) else ""
    expiry = str(
        properties.get("expiryDate")
        or properties.get("expiryDateTime")
        or ""
    )[:10]
    return {
        "reservationId": identifier.lower(),
        "orderId": order_id,
        "displayName": str(properties.get("displayName") or item.get("name") or ""),
        "sku": str((item.get("sku") or {}).get("name") or ""),
        "resourceType": str(properties.get("reservedResourceType") or ""),
        "region": str(item.get("location") or ""),
        "quantity": int(properties.get("quantity") or 0),
        "term": str(properties.get("term") or ""),
        "scopeType": str(properties.get("appliedScopeType") or ""),
        "state": str(properties.get("provisioningState") or ""),
        "expiryDate": expiry or None,
        "utilization1d": utilization[1],
        "utilization7d": utilization[7],
        "utilization30d": utilization[30],
    }


def normalize_recommendation(
    item: dict[str, Any], subscription_id: str, subscription_name: str
) -> dict[str, Any]:
    properties = item.get("properties") or {}
    return {
        "subscriptionId": subscription_id,
        "subscriptionName": subscription_name,
        "scope": str(properties.get("scope") or ""),
        "resourceType": str(properties.get("resourceType") or ""),
        "sku": str(properties.get("skuName") or item.get("sku") or ""),
        "region": str(item.get("location") or ""),
        "term": str(properties.get("term") or ""),
        "lookBack": str(properties.get("lookBackPeriod") or ""),
        "recommendedQuantity": float(
            properties.get("recommendedQuantity") or 0
        ),
        "costWithoutCommitment": (
            float(properties["costWithNoReservedInstances"])
            if properties.get("costWithNoReservedInstances") is not None
            else None
        ),
        "costWithCommitment": (
            float(properties["totalCostWithReservedInstances"])
            if properties.get("totalCostWithReservedInstances") is not None
            else None
        ),
        "netSavings": (
            float(properties["netSavings"])
            if properties.get("netSavings") is not None
            else None
        ),
    }


def fetch_commitments(
    *,
    credential: Any,
    management_endpoint: str,
    subscriptions: list[dict[str, Any]],
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """Fetch reservation inventory and recommendations, tolerating gaps.

    Missing rights degrade to actionable messages instead of failures:
    partial data still lands, and the report says exactly what to grant.
    """
    endpoint = management_endpoint.rstrip("/")
    token = credential.get_token(f"{endpoint}/.default").token
    reservations: list[dict[str, Any]] = []
    reservation_error = ""
    try:
        reservations = [
            normalize_reservation(item)
            for item in _paged(
                RESERVATIONS_URL.format(endpoint=endpoint),
                token,
                timeout_seconds,
            )
        ]
    except HTTPError as error:
        message = _http_error_message(error)
        reservation_error = (
            f"Reservation inventory unavailable ({message}). "
            f"{RESERVATIONS_READER_HINT}"
            if error.code in (401, 403)
            else f"Reservation inventory failed: {message}"
        )
    except _TRANSPORT_ERRORS as error:
        reservation_error = f"Reservation inventory failed: {error}"

    recommendations: list[dict[str, Any]] = []
    recommendation_errors: list[str] = []
    for subscription in subscriptions:
        subscription_id = str(subscription.get("subscriptionId") or "")
        if not subscription_id:
            continue
        label = str(subscription.get("label") or subscription_id)
        try:
            recommendations.extend(
                normalize_recommendation(item, subscription_id, label)
                for item in _paged(
                    RECOMMENDATIONS_URL.format(
                        endpoint=endpoint, subscription=subscription_id
                    ),
                    token,
                    timeout_seconds,
                )
            )
        except HTTPError as error:
            recommendation_errors.append(
                f"{label}: {_http_error_message(error)}"
            )
        except _TRANSPORT_ERRORS as error:
            recommendation_errors.append(f"{label}: {error}")

    return {
        "reservations": reservations,
        "recommendations": recommendations,
        "reservationError": reservation_error,
        "recommendationErrors": recommendation_errors,
    }


def _post_json(
    url: str, token: str, body: dict[str, Any], timeout_seconds: int
) -> tuple[int, dict[str, Any], dict[str, str]]:
    request = Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    with urlopen(request, timeout=timeout_seconds) as response:
        payload = response.read().decode("utf-8")
        headers = {k.lower(): v for k, v in response.headers.items()}
        return response.status, (json.loads(payload) if payload else {}), headers


def normalize_savings_plan_order(item: dict[str, Any]) -> dict[str, Any]:
    properties = item.get("properties") or {}
    commitment = properties.get("commitment") or {}
    plan = properties.get("plan") or {}
    applied_scopes = properties.get("appliedScopes") or []
    identifier = str(item.get("id") or "")
    utilization = _utilization(properties)
    hourly = commitment.get("amount")
    grain = str(commitment.get("grain") or "").lower()
    if hourly is not None and grain and grain != "hourly":
        hourly = None
    return {
        "savingsPlanId": identifier.lower(),
        "orderId": str(item.get("name") or ""),
        "displayName": str(properties.get("displayName") or ""),
        "hourlyCommitment": float(hourly) if hourly is not None else None,
        "currency": str(commitment.get("currencyCode") or plan.get("currencyCode") or ""),
        "term": str(plan.get("term") or properties.get("term") or ""),
        "scopeType": str(properties.get("appliedScopeType") or ""),
        "appliedScopes": [str(scope) for scope in applied_scopes],
        "purchaseDate": str(properties.get("purchaseDateTime") or "")[:10] or None,
        "expiryDate": str(properties.get("expiryDateTime") or "")[:10] or None,
        "billingPlan": str(properties.get("billingPlan") or ""),
        "state": str(properties.get("provisioningState") or ""),
        "utilization1d": utilization[1],
        "utilization7d": utilization[7],
        "utilization30d": utilization[30],
    }


def _number(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def normalize_sp_recommendation(
    item: dict[str, Any], subscription_id: str, subscription_name: str
) -> dict[str, Any]:
    """Flatten one ``benefitRecommendations`` item (kind SavingsPlan).

    ``properties.recommendationDetails`` is the proposed commitment;
    ``properties.allRecommendationDetails.value`` is the ladder of
    candidates it was chosen from; ``properties.usage.charges`` is the
    hourly on-demand spend over the look-back period.
    """
    properties = item.get("properties") or {}
    details = properties.get("recommendationDetails") or {}
    candidates = (properties.get("allRecommendationDetails") or {}).get(
        "value"
    ) or []
    usage = properties.get("usage") or {}
    return {
        "subscriptionId": subscription_id,
        "subscriptionName": subscription_name,
        "kind": str(item.get("kind") or properties.get("kind") or ""),
        "scope": str(properties.get("scope") or ""),
        "lookBack": str(properties.get("lookBackPeriod") or ""),
        "term": str(properties.get("term") or ""),
        "recommendedCommitment": _number(details.get("commitmentAmount")),
        "candidateCommitments": [
            amount
            for amount in (
                _number(candidate.get("commitmentAmount"))
                for candidate in candidates
                if isinstance(candidate, dict)
            )
            if amount is not None
        ],
        "savingsAmount": _number(details.get("savingsAmount")),
        "savingsPercentage": _number(details.get("savingsPercentage")),
        "costWithoutCommitment": _number(properties.get("costWithoutBenefit")),
        "benefitCost": _number(details.get("benefitCost")),
        "overageCost": _number(details.get("overageCost")),
        "wasteCost": _number(details.get("wastageCost")),
        "coverage": _number(details.get("coveragePercentage")),
        "utilization": _number(details.get("averageUtilizationPercentage")),
        "currency": str(properties.get("currencyCode") or ""),
        "firstConsumptionDate": str(properties.get("firstConsumptionDate") or ""),
        "lastConsumptionDate": str(properties.get("lastConsumptionDate") or ""),
        "hourlyChargeSeries": list(usage.get("charges") or []),
    }


def fetch_savings_plans(
    *,
    credential: Any,
    management_endpoint: str,
    subscriptions: list[dict[str, Any]],
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """Fetch Savings Plan inventory and SP recommendations, tolerating gaps.

    The Savings Plan order inventory needs the Savings plan reader role at
    /providers/Microsoft.BillingBenefits. Without it (401/403) savings plans
    count as not configured for this tenant: ``savingsPlans`` is empty,
    ``savingsPlanNote`` explains, and ``savingsPlanError`` stays empty so the
    job does not fail on a feed the operator chose not to enable. Other
    failures (5xx, transport errors) are real errors. Per-subscription
    recommendations use the Reader access already granted.
    """
    endpoint = management_endpoint.rstrip("/")
    token = credential.get_token(f"{endpoint}/.default").token

    plans: list[dict[str, Any]] = []
    plan_error = ""
    plan_note = ""
    try:
        plans = [
            normalize_savings_plan_order(item)
            for item in _paged(
                SAVINGS_PLAN_ORDERS_URL.format(endpoint=endpoint),
                token,
                timeout_seconds,
            )
        ]
    except HTTPError as error:
        message = _http_error_message(error)
        if error.code in (401, 403):
            plan_note = (
                f"Savings Plan inventory not configured ({message[:8].strip()}); "
                f"skipped. {SAVINGS_PLAN_READER_HINT}"
            )
        else:
            plan_error = f"Savings Plan inventory failed: {message}"
    except _TRANSPORT_ERRORS as error:
        plan_error = f"Savings Plan inventory failed: {error}"

    recommendations: list[dict[str, Any]] = []
    recommendation_errors: list[str] = []
    recommendation_notes: list[str] = []
    for subscription in subscriptions:
        subscription_id = str(subscription.get("subscriptionId") or "")
        if not subscription_id:
            continue
        label = str(subscription.get("label") or subscription_id)
        for term in BENEFIT_RECOMMENDATION_TERMS:
            try:
                for item in _paged(
                    benefit_recommendations_url(
                        endpoint,
                        subscription_id,
                        BENEFIT_RECOMMENDATION_LOOK_BACK,
                        term,
                    ),
                    token,
                    timeout_seconds,
                ):
                    kind = str(
                        item.get("kind")
                        or (item.get("properties") or {}).get("kind")
                        or ""
                    )
                    if kind.lower() == "savingsplan":
                        recommendations.append(
                            normalize_sp_recommendation(item, subscription_id, label)
                        )
            except HTTPError as error:
                message = _http_error_message(error)
                if error.code == 404:
                    # Savings plans are not offered on this subscription
                    # (disabled, or an offer type without the benefit): an
                    # empty feed, not a failed one.
                    recommendation_notes.append(
                        f"{label}: savings plan recommendations not offered ({message})"
                    )
                    break
                recommendation_errors.append(f"{label} ({term}): {message}")
            except _TRANSPORT_ERRORS as error:
                recommendation_errors.append(f"{label} ({term}): {error}")

    return {
        "savingsPlans": plans,
        "recommendations": recommendations,
        "savingsPlanError": plan_error,
        "savingsPlanNote": plan_note,
        "recommendationErrors": recommendation_errors,
        "recommendationNotes": recommendation_notes,
    }


def fetch_benefit_utilization(
    *,
    credential: Any,
    management_endpoint: str,
    subscriptions: list[dict[str, Any]],
    start_date: str,
    end_date: str,
    grain: str = "Hourly",
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """Collect realized benefit utilization summaries per subscription.

    Asynchronous Cost Management report: POST, then poll the Location
    header until the report is ready. Failures degrade to messages so one
    blocked subscription never hides the others.
    """
    endpoint = management_endpoint.rstrip("/")
    token = credential.get_token(f"{endpoint}/.default").token
    summaries: list[dict[str, Any]] = []
    errors: list[str] = []
    for subscription in subscriptions:
        subscription_id = str(subscription.get("subscriptionId") or "")
        if not subscription_id:
            continue
        label = str(subscription.get("label") or subscription_id)
        try:
            status, _body, headers = _post_json(
                BENEFIT_UTILIZATION_REPORT_URL.format(
                    endpoint=endpoint, subscription=subscription_id
                ),
                token,
                {
                    "metric": "UtilizedPercentage",
                    "grain": grain,
                    "grouping": {"type": "Dimension", "name": "BenefitId"},
                    "filter": {
                        "and": [
                            {
                                "name": "UsageDate",
                                "operator": "GreaterThanOrEqualTo",
                                "value": start_date,
                            },
                            {
                                "name": "UsageDate",
                                "operator": "LessThanOrEqualTo",
                                "value": end_date,
                            },
                        ]
                    },
                },
                timeout_seconds,
            )
            location = headers.get("location", "")
            if status not in (200, 202) or not location:
                errors.append(f"{label}: report not accepted (HTTP {status}).")
                continue
            report: dict[str, Any] = {}
            for _attempt in range(BENEFIT_UTILIZATION_MAX_POLLS):
                time.sleep(BENEFIT_UTILIZATION_POLL_SECONDS)
                report = _get_json(location, token, timeout_seconds)
                if report.get("properties", {}).get("provisioningState") in (
                    "Succeeded",
                    "Failed",
                ) or report.get("value") is not None:
                    break
            rows = report.get("value")
            if rows is None:
                errors.append(f"{label}: benefit utilization report did not complete.")
                continue
            for row in rows:
                summaries.append(
                    {
                        "subscriptionId": subscription_id,
                        "subscriptionName": label,
                        "benefitId": str(
                            (row.get("grouping") or {}).get("value")
                            or row.get("benefitId")
                            or ""
                        ),
                        "usageDate": str(row.get("usageDate") or "")[:10],
                        "grain": grain,
                        "utilizedPercentage": (
                            float(row["utilizedPercentage"])
                            if row.get("utilizedPercentage") is not None
                            else None
                        ),
                        "requiredCommitment": (
                            float(row["requiredCommitment"])
                            if row.get("requiredCommitment") is not None
                            else None
                        ),
                        "utilizedAmount": (
                            float(row["utilizedAmount"])
                            if row.get("utilizedAmount") is not None
                            else None
                        ),
                    }
                )
        except HTTPError as error:
            errors.append(f"{label}: {_http_error_message(error)}")
        except _TRANSPORT_ERRORS as error:
            errors.append(f"{label}: {error}")
    return {"summaries": summaries, "errors": errors}
