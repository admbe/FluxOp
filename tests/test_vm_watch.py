"""VM watchlist: request validation, id normalization, cache behaviour."""

import unittest
from datetime import datetime, timezone

from api import vm_watch as watch


class ValidateTests(unittest.TestCase):
    def test_empty_refused(self):
        self.assertIsNotNone(watch.validate_request([], 6))

    def test_too_many_refused(self):
        ids = [f"/subscriptions/s/resourceGroups/r/providers/Microsoft.Compute/virtualMachines/vm{i}" for i in range(watch.MAX_VMS + 1)]
        self.assertIsNotNone(watch.validate_request(ids, 6))
        self.assertIsNone(watch.validate_request(ids[: watch.MAX_VMS], 6))

    def test_bad_window_refused(self):
        self.assertIsNotNone(watch.validate_request(["/subscriptions/s/x"], 48))

    def test_non_arm_refused(self):
        self.assertIsNotNone(watch.validate_request(["not-an-id"], 6))

    def test_ok(self):
        self.assertIsNone(
            watch.validate_request(["/subscriptions/s/resourceGroups/r/providers/Microsoft.Compute/virtualMachines/vm1"], 24)
        )


class NormalizeTests(unittest.TestCase):
    def test_string_split_lower_dedupe(self):
        self.assertEqual(
            watch.normalize_vm_ids("/SUB/a, /sub/b, /SUB/a "),
            ["/sub/a", "/sub/b"],
        )

    def test_non_string_empty(self):
        self.assertEqual(watch.normalize_vm_ids(None), [])
        self.assertEqual(watch.normalize_vm_ids(42), [])


class FakeDb:
    def __init__(self, vm_rows=(), memory_rows=()):
        self.vm_rows = vm_rows
        self.memory_rows = memory_rows

    def connect(self, read_only=False):
        outer = self

        class Conn:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                outer.last_sql = sql

                class Rows:
                    def fetchall(self_inner):
                        if "resources_current" in sql:
                            if params:
                                wanted = {str(item).lower() for item in params}
                                return [row for row in outer.vm_rows if str(row[0]).lower() in wanted]
                            return outer.vm_rows
                        return outer.memory_rows

                return Rows()

        return Conn()


class FakeCredential:
    calls = 0
    scopes: list = []

    def get_token(self, scope):
        type(self).calls += 1
        type(self).scopes.append(scope)

        class Token:
            token = "fake"

        return Token()


class RefusingCredential:
    def get_token(self, scope):
        raise RuntimeError("AADSTS500011: resource principal not found")


VM_ROW = ("/subscriptions/s/resourcegroups/r/providers/microsoft.compute/virtualmachines/vm1",
          "vm1", "s", "westeurope")
VM_ROWS_TAGGED = [
    ("/subscriptions/s/resourcegroups/r/providers/microsoft.compute/virtualmachines/erp-1", "erp-1", "s", "westeurope", '{"app": "ERP", "env": "prod"}'),
    ("/subscriptions/s/resourcegroups/r/providers/microsoft.compute/virtualmachines/erp-2", "erp-2", "s", "westeurope", '{"app": "erp"}'),
    ("/subscriptions/s/resourcegroups/r/providers/microsoft.compute/virtualmachines/web-1", "web-1", "s", "westeurope", '{"app": "web", "env": "prod"}'),
    ("/subscriptions/s/resourcegroups/r/providers/microsoft.compute/virtualmachines/bare", "bare", "s", "westeurope", None),
]


class ScopeTests(unittest.TestCase):
    """The metrics token scope is the whole scope: no second ``/.default``."""

    def setUp(self):
        watch.clear_cache()
        FakeCredential.calls = 0
        FakeCredential.scopes = []

    def test_token_requested_for_the_exact_scope(self):
        real = watch._request_json
        watch._request_json = lambda request, timeout=60: {"responses": []}
        try:
            watch.fetch_series(FakeCredential(), "https://management.azure.com", [dict(resourceId=VM_ROW[0], subscriptionId="s", region="westeurope")], 6)
        finally:
            watch._request_json = real
        self.assertEqual(FakeCredential.scopes, ["https://metrics.monitor.azure.com/.default"])

    def test_refused_token_is_unavailable_not_a_crash(self):
        with self.assertRaises(watch.WatchUnavailable) as caught:
            watch.fetch_series(RefusingCredential(), "https://management.azure.com", [dict(resourceId=VM_ROW[0], subscriptionId="s", region="westeurope")], 6)
        self.assertIn("AADSTS500011", str(caught.exception))


class BatchRequestTests(unittest.TestCase):
    """The metrics data plane is regional and takes the resource ids in the body."""

    def setUp(self):
        watch.clear_cache()
        FakeCredential.calls = 0
        FakeCredential.scopes = []

    def test_regional_get_batch_with_resource_ids(self):
        import json
        seen = {}

        def fake(request, timeout=60):
            seen["url"] = request.full_url
            seen["body"] = json.loads(request.data.decode("utf-8"))
            return {"values": [{"resourceid": VM_ROW[0].upper(), "value": [
                {"name": {"value": "Percentage CPU"}, "unit": "Percent",
                 "timeseries": [{"data": [{"timeStamp": "2026-09-22T01:05:00Z", "average": 12.5}, {"timeStamp": "2026-09-22T01:00:00Z", "average": 3.0}]}]}]}]}

        real = watch._request_json
        watch._request_json = fake
        try:
            errors: list[str] = []
            series = watch.fetch_series(FakeCredential(), "https://management.azure.com", [dict(resourceId=VM_ROW[0], subscriptionId="s", region="West Europe")], 6, errors=errors)
        finally:
            watch._request_json = real
        self.assertTrue(seen["url"].startswith("https://westeurope.metrics.monitor.azure.com/subscriptions/s/metrics:getBatch?"))
        self.assertIn("interval=PT5M", seen["url"])
        self.assertEqual(seen["body"], {"resourceids": [VM_ROW[0]]})
        self.assertEqual(errors, [])
        cpu = series[VM_ROW[0].lower()][0]
        self.assertEqual(cpu["metric"], "Percentage CPU")
        self.assertEqual([point[1] for point in cpu["points"]], [3.0, 12.5])

    def test_batch_failure_is_reported_not_swallowed(self):
        def fake(request, timeout=60):
            raise RuntimeError("HTTP 403: forbidden")

        real = watch._request_json
        watch._request_json = fake
        try:
            errors: list[str] = []
            series = watch.fetch_series(FakeCredential(), "https://management.azure.com", [dict(resourceId=VM_ROW[0], subscriptionId="s", region="westeurope")], 6, errors=errors)
        finally:
            watch._request_json = real
        self.assertEqual(series[VM_ROW[0].lower()], [])
        self.assertEqual(len(errors), 1)
        self.assertIn("westeurope", errors[0])
        self.assertIn("HTTP 403", errors[0])


class WatchSweepTests(unittest.TestCase):
    def setUp(self):
        watch.clear_cache()
        FakeCredential.calls = 0
        FakeCredential.scopes = []

    def test_malformed_region_is_never_used_as_a_host(self):
        calls = []
        real = watch._request_json
        watch._request_json = lambda request, timeout=60: calls.append(request.full_url) or {"values": []}
        try:
            errors: list[str] = []
            watch.fetch_series(FakeCredential(), "", [dict(resourceId=VM_ROW[0], subscriptionId="s", region="evil.example.com/")], 6, errors=errors)
        finally:
            watch._request_json = real
        self.assertEqual(calls, [])
        self.assertEqual(len(errors), 1)

    def test_payload_with_errors_is_not_cached(self):
        real_fetch = watch.fetch_series

        def failing(credential, endpoint, targets, window_hours, *, now=None, errors=None):
            errors.append("Azure Monitor westeurope: HTTP 429")
            return {}

        watch.fetch_series = failing
        try:
            database = FakeDb(vm_rows=[VM_ROW])
            watch.build_payload(database, FakeCredential(), "", [VM_ROW[0]], 6)
            self.assertEqual(watch._cache, {})
        finally:
            watch.fetch_series = real_fetch


class TagTests(unittest.TestCase):
    def setUp(self):
        watch.clear_cache()

    def test_catalogue_counts_keys_and_values(self):
        catalogue = watch.tag_catalogue(FakeDb(vm_rows=VM_ROWS_TAGGED))
        self.assertEqual(catalogue["vms"], 4)
        keys = {item["key"]: item for item in catalogue["keys"]}
        self.assertEqual(keys["app"]["vms"], 3)
        self.assertEqual([value["value"] for value in keys["app"]["values"]], ["ERP", "erp", "web"])
        self.assertEqual(keys["env"]["values"][0], {"value": "prod", "vms": 2})
        self.assertFalse(catalogue["virtualTags"])

    def test_vms_by_tag_is_case_insensitive_and_capped(self):
        ids, matched = watch.vms_by_tag(FakeDb(vm_rows=VM_ROWS_TAGGED), "APP", "Erp")
        self.assertEqual(matched, 2)
        self.assertEqual([item.rsplit("/", 1)[-1] for item in ids], ["erp-1", "erp-2"])
        self.assertEqual(watch.vms_by_tag(FakeDb(vm_rows=VM_ROWS_TAGGED), "app", "nope"), ([], 0))

    def test_virtual_tags_enrich_the_index(self):
        db = FakeDb(vm_rows=VM_ROWS_TAGGED)
        db.effective_virtual_tags_for = lambda ids: {VM_ROWS_TAGGED[3][0]: {"app": {"value": "erp", "source": "rule"}}}
        ids, matched = watch.vms_by_tag(db, "app", "erp")
        self.assertEqual(matched, 3)
        self.assertIn(VM_ROWS_TAGGED[3][0], ids)
        self.assertTrue(watch.tag_catalogue(db)["virtualTags"])

    def test_payload_by_tag(self):
        import api.vm_watch as module

        real_fetch = module.fetch_series
        module.fetch_series = lambda *args, **kwargs: {}
        try:
            payload = watch.build_payload(
                FakeDb(vm_rows=VM_ROWS_TAGGED), FakeCredential(), "https://management.azure.com", [], 6, tag=("app", "erp"),
            )
        finally:
            module.fetch_series = real_fetch
        self.assertEqual([vm["name"] for vm in payload["vms"]], ["erp-1", "erp-2"])
        self.assertEqual(payload["tag"], {"key": "app", "value": "erp", "matched": 2, "truncated": False})


class PayloadTests(unittest.TestCase):
    def setUp(self):
        watch.clear_cache()
        FakeCredential.calls = 0

    def test_unknown_ids_reported_not_fetched(self):
        db = FakeDb(vm_rows=[])
        payload = watch.build_payload(
            db, FakeCredential(), "https://management.azure.com",
            ["/subscriptions/s/ghost"], 6,
        )
        self.assertEqual(payload["unknownIds"], ["/subscriptions/s/ghost"])
        self.assertEqual(payload["vms"], [])
        self.assertEqual(FakeCredential.calls, 0)

    def test_cache_hit_skips_credential(self):
        import api.vm_watch as module

        real_fetch = module.fetch_series
        module.fetch_series = lambda *args, **kwargs: {"x": []}
        try:
            db = FakeDb(vm_rows=[VM_ROW])
            first = watch.build_payload(
                db, FakeCredential(), "https://management.azure.com",
                [VM_ROW[0]], 6,
            )
            self.assertFalse(first["cacheHit"])
            self.assertEqual(FakeCredential.calls, 0)
            second = watch.build_payload(
                db, FakeCredential(), "https://management.azure.com",
                [VM_ROW[0]], 6,
            )
            self.assertTrue(second["cacheHit"])
        finally:
            module.fetch_series = real_fetch


if __name__ == "__main__":
    unittest.main()
