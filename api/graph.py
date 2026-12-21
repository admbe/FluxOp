"""Microsoft Graph client: users, their licences and sign-in activity.

The App Service managed identity holds the application permissions this
needs (granted 2026-09-12): User.Read.All for users and their assigned
licences, AuditLog.Read.All for signInActivity, and Organization.Read.All for
the tenant's subscribed SKUs. Like the other Azure REST clients in api/, it
uses urllib.
"""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import time
from typing import Any, Callable, Iterable, Iterator, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

GRAPH_ENDPOINT = "https://graph.microsoft.com"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"

# GET /users allows $top up to 999, but less when signInActivity is selected
# or filtered: the Microsoft Graph documentation this was written against
# gives 120 (a larger $top is served in pages of at most 120). 120 is valid
# under either limit, so it is both the default and the ceiling here.
SIGN_IN_ACTIVITY_PAGE_SIZE = 120
MAX_PAGE_SIZE = 999

# What the rules read, then the report columns. Deliberately no mail,
# aliases, phone numbers or addresses.
USER_SELECT: tuple[str, ...] = (
    "id",
    "displayName",
    "userPrincipalName",
    "userType",
    "accountEnabled",
    "employeeId",
    "onPremisesExtensionAttributes",
    "assignedLicenses",
    "signInActivity",
    "department",
    "companyName",
    "jobTitle",
    "country",
    "usageLocation",
    "employeeType",
    "createdDateTime",
)

RETRYABLE_STATUS_CODES = frozenset({429, 503, 504})
DEFAULT_MAX_ATTEMPTS = 6
DEFAULT_TIMEOUT_SECONDS = 60.0
# Longest single wait, Retry-After included. Kudu stops a triggered WebJob
# after 120 seconds without output; the job prints before each wait.
MAX_RETRY_WAIT_SECONDS = 100.0
_TOKEN_REFRESH_MARGIN_SECONDS = 300

# (url, headers, timeout) -> (status, headers, body). HTTP error statuses are
# returned, not raised; network failures raise.
Transport = Callable[[str, Mapping[str, str], float], "tuple[int, Mapping[str, str], bytes]"]
# (reason, attempt that failed, seconds about to be waited)
RetryCallback = Callable[[str, int, float], None]


class GraphError(RuntimeError):
    """A Microsoft Graph request failed and is not retried (any more)."""

    def __init__(self, message: str, status_code: int | None = None):
        self.status_code = status_code
        super().__init__(message)


def urllib_transport(
    url: str, headers: Mapping[str, str], timeout: float
) -> tuple[int, Mapping[str, str], bytes]:
    request = Request(url, method="GET", headers=dict(headers))
    try:
        with urlopen(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items()), response.read()
    except HTTPError as error:
        try:
            body = error.read()
        except (AttributeError, OSError, ValueError):
            body = b""
        return error.code, dict(error.headers.items()) if error.headers else {}, body


def retry_after_seconds(
    headers: Mapping[str, str], now: datetime | None = None
) -> float | None:
    """Seconds asked for by a Retry-After header (delta-seconds or HTTP-date)."""
    value = next(
        (str(item).strip() for name, item in headers.items() if str(name).lower() == "retry-after"),
        "",
    )
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (moment - (now or datetime.now(timezone.utc))).total_seconds())


def _error_message(status: int, body: bytes) -> str:
    text = body.decode("utf-8", errors="replace")
    try:
        detail = json.loads(text).get("error") or {}
        message = f"{detail.get('code') or 'error'}: {detail.get('message') or ''}"
    except (ValueError, AttributeError):
        message = text
    return f"Microsoft Graph HTTP {status}: {message.strip()[:400]}"


def _units(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


class GraphClient:
    def __init__(
        self,
        credential: Any,
        *,
        endpoint: str = GRAPH_ENDPOINT,
        transport: Transport | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        sleep: Callable[[float], None] = time.sleep,
        on_retry: RetryCallback | None = None,
    ) -> None:
        self._credential = credential
        self._endpoint = endpoint.rstrip("/")
        self._transport = transport or urllib_transport
        self._timeout = timeout_seconds
        self._max_attempts = max(1, int(max_attempts))
        self._sleep = sleep
        self._on_retry = on_retry
        self._token: Any = None

    def _access_token(self) -> str:
        token = self._token
        if token is None or token.expires_on - time.time() < _TOKEN_REFRESH_MARGIN_SECONDS:
            token = self._credential.get_token(GRAPH_SCOPE)
            self._token = token
        return token.token

    def _wait(self, reason: str, attempt: int, seconds: float) -> None:
        delay = min(max(0.0, seconds), MAX_RETRY_WAIT_SECONDS)
        if self._on_retry is not None:
            self._on_retry(reason, attempt, delay)
        self._sleep(delay)

    def _get(self, url: str) -> dict[str, Any]:
        for attempt in range(1, self._max_attempts + 1):
            final = attempt == self._max_attempts
            headers = {
                "Authorization": f"Bearer {self._access_token()}",
                "Accept": "application/json",
            }
            try:
                status, response_headers, body = self._transport(url, headers, self._timeout)
            except (URLError, TimeoutError, ConnectionError) as error:
                if final:
                    raise GraphError(
                        f"Microsoft Graph request failed after {attempt} attempts: {error}"
                    ) from error
                self._wait(f"request failed ({type(error).__name__})", attempt, float(2**attempt))
                continue
            if 200 <= status < 300:
                try:
                    payload = json.loads(body.decode("utf-8") or "{}")
                except ValueError as error:
                    raise GraphError("Microsoft Graph returned a body that is not JSON.", status) from error
                if not isinstance(payload, dict):
                    raise GraphError("Microsoft Graph returned an unexpected JSON shape.", status)
                return payload
            if status in RETRYABLE_STATUS_CODES:
                if not final:
                    requested = retry_after_seconds(response_headers)
                    self._wait(
                        f"HTTP {status}",
                        attempt,
                        requested if requested is not None else float(2**attempt),
                    )
                    continue
                raise GraphError(
                    f"{_error_message(status, body)} (after {attempt} attempts)", status
                )
            raise GraphError(_error_message(status, body), status)
        raise GraphError("Microsoft Graph request was not attempted.")

    def _paged(self, url: str) -> Iterator[dict[str, Any]]:
        next_url: str | None = url
        while next_url:
            # The bearer token goes only to the Graph endpoint.
            if not next_url.startswith(self._endpoint + "/"):
                raise GraphError("Microsoft Graph returned a next page link outside the Graph endpoint.")
            payload = self._get(next_url)
            items = payload.get("value")
            if items is None:
                items = []
            if not isinstance(items, list):
                raise GraphError("Microsoft Graph returned a page whose value is not a list.")
            yield from items
            link = payload.get("@odata.nextLink")
            next_url = str(link) if link else None

    def list_subscribed_skus(self) -> list[dict[str, Any]]:
        """The tenant's subscribed SKUs with prepaid and consumed units."""
        skus: list[dict[str, Any]] = []
        for item in self._paged(f"{self._endpoint}/v1.0/subscribedSkus"):
            if not isinstance(item, Mapping):
                raise GraphError("Microsoft Graph returned a subscribed SKU that is not an object.")
            prepaid = item.get("prepaidUnits")
            prepaid = prepaid if isinstance(prepaid, Mapping) else {}
            skus.append(
                {
                    "skuId": str(item.get("skuId") or ""),
                    "skuPartNumber": item.get("skuPartNumber"),
                    "prepaidUnits": {
                        name: _units(prepaid.get(name))
                        for name in ("enabled", "suspended", "warning")
                    },
                    "consumedUnits": _units(item.get("consumedUnits")),
                }
            )
        return skus

    def iter_users(
        self,
        select: Iterable[str] = USER_SELECT,
        page_size: int = SIGN_IN_ACTIVITY_PAGE_SIZE,
    ) -> Iterator[dict[str, Any]]:
        """Stream users with ``$select``, following ``@odata.nextLink``.

        ``page_size`` is capped at SIGN_IN_ACTIVITY_PAGE_SIZE when
        signInActivity is selected, otherwise at MAX_PAGE_SIZE.
        """
        if isinstance(select, str):
            raise TypeError("select must be an iterable of property names, not a string")
        fields = [str(name).strip() for name in select if str(name).strip()]
        if not fields:
            raise ValueError("select must name at least one property")
        if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1:
            raise ValueError("page_size must be a positive integer")
        ceiling = (
            SIGN_IN_ACTIVITY_PAGE_SIZE
            if any(name.lower() == "signinactivity" for name in fields)
            else MAX_PAGE_SIZE
        )
        query = urlencode(
            {"$select": ",".join(fields), "$top": min(page_size, ceiling)}, safe="$,"
        )
        return self._paged(f"{self._endpoint}/v1.0/users?{query}")
