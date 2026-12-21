"""api/extensions: optional features reach the core only through its helpers."""

from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from api import extensions
from api.extensions import Feature, FreshnessSource


def feature(name, **kwargs):
    return Feature(name=name, **kwargs)


class ExtensionHelperTests(unittest.TestCase):
    def use(self, *items):
        patcher = patch.object(extensions, "features", return_value=tuple(items))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_every_loaded_feature_is_enabled_and_named_once(self):
        loaded = extensions.features()
        self.assertTrue(all(isinstance(item, Feature) and item.enabled for item in loaded))
        self.assertEqual(len({item.name for item in loaded}), len(loaded))

    def test_helpers_combine_every_feature(self):
        class MixinA:
            pass

        router = object()
        self.use(
            feature("a", database_mixin=MixinA, operational_schema="CREATE TABLE a (x INTEGER);\n",
                    router=lambda: router,
                    freshness={"A": FreshnessSource("A job", 30, 24, "Daily", (1, 2))},
                    latest_runs=lambda db: {"A": ("at", 3)}),
            feature("b", operational_schema="CREATE TABLE b (x INTEGER);\n",
                    triggers={"B": "run-b"}, run_trigger=lambda trigger, database: {"source": trigger}),
        )
        self.assertEqual(extensions.database_mixins(), (MixinA,))
        self.assertEqual(extensions.operational_schema(),
                         "CREATE TABLE a (x INTEGER);\nCREATE TABLE b (x INTEGER);\n")
        self.assertEqual(extensions.routers(), [router])
        self.assertEqual(extensions.freshness_sources()["A"].daily_at, (1, 2))
        self.assertEqual(extensions.latest_runs(Mock()), {"A": ("at", 3)})
        self.assertEqual(extensions.job_triggers(), {"B": "run-b"})
        self.assertTrue(extensions.runs_trigger("run-b"))
        self.assertFalse(extensions.runs_trigger("inventory"))
        self.assertEqual(extensions.run_trigger("run-b", Mock()), {"source": "run-b"})
        with self.assertRaises(KeyError):
            extensions.run_trigger("inventory", Mock())

    def test_a_failing_inventory_hook_never_stops_the_others(self):
        seen = []

        def broken(database, resources):
            raise RuntimeError("down")

        self.use(
            feature("broken", after_inventory=broken),
            feature("fine", after_inventory=lambda database, resources: seen.append(len(resources))),
        )
        failures = extensions.after_inventory(Mock(), [{}, {}])
        self.assertEqual([(name, str(error)) for name, error in failures], [("broken", "down")])
        self.assertEqual(seen, [2])

    def test_no_features_leave_the_core_unchanged(self):
        self.use()
        self.assertEqual(extensions.database_mixins(), ())
        self.assertEqual(extensions.operational_schema(), "")
        self.assertEqual(extensions.routers(), [])
        self.assertEqual(extensions.job_triggers(), {})
        self.assertEqual(extensions.after_inventory(Mock(), []), [])


if __name__ == "__main__":
    unittest.main()
