"""api.graph over a fake transport: paging, throttling and field selection.

No network: every response is scripted.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import time
import unittest
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

from azure.core.credentials import AccessToken

from api import graph
from api.graph import GraphClient, GraphError

USERS_URL = "https://graph.microsoft.com/v1.0/users"


class FakeCredential:
    def __init__(self, lifetime_seconds: float = 3600):
        self.lifetime_seconds = lifetime_seconds
        self.requests: list[tuple[str, ...]] = []

    def get_token(self, *scopes: str) -> AccessToken:
        self.requests.append(scopes)
        return AccessToken(
            f"token-{len(self.requests)}", int(time.time() + self.lifetime_seconds)
        )


class FakeTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url, headers, timeout):
        self.calls.append((url, dict(headers)))
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def ok(payload):
    return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode()


def failure(status, headers=None, code="TooManyRequests", message="Slow down"):
    body = json.dumps({"error": {"code": code, "message": message}}).encode()
    return status, headers or {}, body


def make_client(transport, credential=None, **options):
    sleeps: list[float] = []
    retries: list[tuple[str, int, float]] = []
    client = GraphClient(
        credential or FakeCredential(),
        transport=transport,
        sleep=sleeps.append,
        on_retry=lambda *event: retries.append(event),
        **options,
    )
    return client, sleeps, retries


def query(url):
    return {name: values[0] for name, values in parse_qs(urlsplit(url).query).items()}


class PagingTests(unittest.TestCase):
    def test_users_stream_across_next_links_with_one_token(self):
        next_link = f"{USERS_URL}?$skiptoken=page-2"
        transport = FakeTransport(
            ok({"value": [{"id": "u1"}, {"id": "u2"}], "@odata.nextLink": next_link}),
            ok({"value": [{"id": "u3"}]}),
        )
        credential = FakeCredential()
        client, sleeps, _ = make_client(transport, credential)

        users = client.iter_users()
        self.assertEqual(transport.calls, [], "pages are fetched lazily")
        self.assertEqual([user["id"] for user in users], ["u1", "u2", "u3"])

        first_url, first_headers = transport.calls[0]
        self.assertTrue(first_url.startswith(USERS_URL + "?"))
        self.assertEqual(query(first_url)["$select"], ",".join(graph.USER_SELECT))
        self.assertEqual(query(first_url)["$top"], "120")
        self.assertEqual(transport.calls[1][0], next_link)
        self.assertEqual(
            [headers["Authorization"] for _, headers in transport.calls],
            ["Bearer token-1", "Bearer token-1"],
        )
        self.assertEqual(credential.requests, [(graph.GRAPH_SCOPE,)])
        self.assertEqual(sleeps, [])

    def test_page_size_is_capped_when_sign_in_activity_is_selected(self):
        self.assertEqual(graph.SIGN_IN_ACTIVITY_PAGE_SIZE, 120)
        transport = FakeTransport(ok({"value": []}), ok({"value": []}), ok({"value": []}))
        client, _, _ = make_client(transport)

        list(client.iter_users(graph.USER_SELECT, 999))
        list(client.iter_users(("id", "displayName"), 999))
        list(client.iter_users(("id", "signInActivity"), 50))

        self.assertEqual(
            [query(url)["$top"] for url, _ in transport.calls], ["120", "999", "50"]
        )
        with self.assertRaises(ValueError):
            client.iter_users(graph.USER_SELECT, 0)
        with self.assertRaises(TypeError):
            client.iter_users("signInActivity")

    def test_user_select_is_the_rule_and_report_fields_only(self):
        rules = {
            "id", "displayName", "userPrincipalName", "userType", "accountEnabled",
            "employeeId", "onPremisesExtensionAttributes", "assignedLicenses",
            "signInActivity",
        }
        report = {
            "department", "companyName", "jobTitle", "country", "usageLocation",
            "employeeType", "createdDateTime",
        }
        # Exact equality: no mail, aliases, phone numbers or addresses.
        self.assertEqual(set(graph.USER_SELECT), rules | report)
        self.assertEqual(len(graph.USER_SELECT), len(set(graph.USER_SELECT)))

    def test_subscribed_skus_keep_part_numbers_and_units(self):
        transport = FakeTransport(
            ok(
                {
                    "value": [
                        {
                            "skuId": "00000000-0000-0000-0000-0000000000e3",
                            "skuPartNumber": "SPE_E3",
                            "prepaidUnits": {
                                "enabled": 1500, "suspended": 2, "warning": 5, "lockedOut": 0,
                            },
                            "consumedUnits": 1437,
                            "servicePlans": [{"servicePlanName": "SAMPLE_PLAN"}],
                        },
                        {
                            "skuId": "00000000-0000-0000-0000-0000000000aa",
                            "skuPartNumber": None,
                            "consumedUnits": None,
                        },
                    ]
                }
            )
        )
        client, _, _ = make_client(transport)

        self.assertEqual(
            client.list_subscribed_skus(),
            [
                {
                    "skuId": "00000000-0000-0000-0000-0000000000e3",
                    "skuPartNumber": "SPE_E3",
                    "prepaidUnits": {"enabled": 1500, "suspended": 2, "warning": 5},
                    "consumedUnits": 1437,
                },
                {
                    "skuId": "00000000-0000-0000-0000-0000000000aa",
                    "skuPartNumber": None,
                    "prepaidUnits": {"enabled": None, "suspended": None, "warning": None},
                    "consumedUnits": None,
                },
            ],
        )
        self.assertEqual(
            transport.calls[0][0], "https://graph.microsoft.com/v1.0/subscribedSkus"
        )

    def test_a_next_link_outside_graph_is_never_followed(self):
        transport = FakeTransport(
            ok(
                {
                    "value": [{"id": "u1"}],
                    "@odata.nextLink": "https://example.invalid/v1.0/users?page=2",
                }
            )
        )
        client, _, _ = make_client(transport)
        users = client.iter_users()

        self.assertEqual(next(users)["id"], "u1")
        with self.assertRaises(GraphError):
            next(users)
        self.assertEqual(len(transport.calls), 1)

    def test_the_token_is_renewed_close_to_expiry(self):
        credential = FakeCredential(lifetime_seconds=60)
        transport = FakeTransport(
            ok({"value": [], "@odata.nextLink": f"{USERS_URL}?$skiptoken=2"}),
            ok({"value": []}),
        )
        client, _, _ = make_client(transport, credential)

        list(client.iter_users())

        self.assertEqual(
            [headers["Authorization"] for _, headers in transport.calls],
            ["Bearer token-1", "Bearer token-2"],
        )


class ThrottlingTests(unittest.TestCase):
    def test_retry_after_is_honoured_and_backoff_applies_without_it(self):
        transport = FakeTransport(
            failure(429, {"Retry-After": "7"}),
            failure(503, code="ServiceUnavailable", message="busy"),
            ok({"value": [{"id": "u1"}]}),
        )
        client, sleeps, retries = make_client(transport)

        self.assertEqual([user["id"] for user in client.iter_users()], ["u1"])
        self.assertEqual(sleeps, [7.0, 4.0])
        self.assertEqual(
            [(reason, attempt) for reason, attempt, _ in retries],
            [("HTTP 429", 1), ("HTTP 503", 2)],
        )
        self.assertEqual(len({url for url, _ in transport.calls}), 1, "the same page is retried")

    def test_retry_after_dates_and_the_wait_ceiling(self):
        self.assertEqual(
            graph.retry_after_seconds(
                {"retry-after": "Wed, 21 Oct 2026 07:28:30 GMT"},
                now=datetime(2026, 10, 21, 7, 28, tzinfo=timezone.utc),
            ),
            30.0,
        )
        self.assertIsNone(graph.retry_after_seconds({}))
        self.assertIsNone(graph.retry_after_seconds({"Retry-After": "soon"}))

        transport = FakeTransport(failure(504, {"Retry-After": "600"}), ok({"value": []}))
        client, sleeps, _ = make_client(transport)
        list(client.iter_users())
        self.assertEqual(sleeps, [graph.MAX_RETRY_WAIT_SECONDS])

    def test_retries_stop_after_the_bounded_number_of_attempts(self):
        transport = FakeTransport(
            *[failure(504, code="GatewayTimeout", message="timeout")] * 3
        )
        client, sleeps, _ = make_client(transport, max_attempts=3)

        with self.assertRaises(GraphError) as caught:
            list(client.iter_users())

        self.assertEqual(caught.exception.status_code, 504)
        self.assertIn("after 3 attempts", str(caught.exception))
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(sleeps, [2.0, 4.0])

    def test_other_errors_fail_at_once_with_the_graph_message(self):
        transport = FakeTransport(
            failure(
                403,
                code="Authorization_RequestDenied",
                message="Insufficient privileges to complete the operation.",
            )
        )
        client, sleeps, _ = make_client(transport)

        with self.assertRaises(GraphError) as caught:
            client.list_subscribed_skus()

        self.assertEqual(caught.exception.status_code, 403)
        self.assertIn("Authorization_RequestDenied", str(caught.exception))
        self.assertEqual((len(transport.calls), sleeps), (1, []))

    def test_network_errors_use_the_same_retry_budget(self):
        transport = FakeTransport(
            URLError("connection reset"), TimeoutError("read timed out"), ok({"value": []})
        )
        client, sleeps, _ = make_client(transport)

        self.assertEqual(client.list_subscribed_skus(), [])
        self.assertEqual(sleeps, [2.0, 4.0])


if __name__ == "__main__":
    unittest.main()
