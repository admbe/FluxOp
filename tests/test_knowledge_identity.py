from __future__ import annotations

import unittest

from api.knowledge.identity import assertion_id, entity_id, entity_type_for, normalize_arm_id, parse_arm_id


VM = "/subscriptions/d338c41c-e62b-4742-a3fc-134b099c68a3/resourceGroups/Prod-Internal-WestUS3-RG/providers/Microsoft.Compute/virtualMachines/AZWAppSQL100"


class NormalizationTests(unittest.TestCase):
    def test_case_variants_normalize_to_one_id(self) -> None:
        self.assertEqual(normalize_arm_id(VM), normalize_arm_id(VM.lower()))
        self.assertEqual(normalize_arm_id(VM), normalize_arm_id(VM.upper()))

    def test_slashes_and_whitespace(self) -> None:
        self.assertEqual(normalize_arm_id("  " + VM + "/  "), VM.lower())
        self.assertEqual(normalize_arm_id(VM.replace("/providers", "//providers")), VM.lower())

    def test_empty(self) -> None:
        self.assertEqual(normalize_arm_id(None), "")
        self.assertEqual(normalize_arm_id(""), "")


class ParseTests(unittest.TestCase):
    def test_simple_resource(self) -> None:
        arm = parse_arm_id(VM)
        assert arm is not None
        self.assertEqual(arm.subscription_id, "d338c41c-e62b-4742-a3fc-134b099c68a3")
        self.assertEqual(arm.resource_group, "prod-internal-westus3-rg")
        self.assertEqual(arm.resource_type, "microsoft.compute/virtualmachines")
        self.assertEqual(arm.name, "azwappsql100")
        self.assertEqual(arm.parent, "/subscriptions/d338c41c-e62b-4742-a3fc-134b099c68a3/resourcegroups/prod-internal-westus3-rg")
        self.assertTrue(arm.is_resource)

    def test_nested_resource_keeps_the_chain(self) -> None:
        nested = "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Sql/servers/srv1/databases/db1"
        arm = parse_arm_id(nested)
        assert arm is not None
        self.assertEqual(arm.resource_type, "microsoft.sql/servers/databases")
        self.assertEqual(arm.name, "db1")
        self.assertEqual(arm.parent, "/subscriptions/s1/resourcegroups/rg/providers/microsoft.sql/servers/srv1")

    def test_scopes_parse_without_segments(self) -> None:
        subscription = parse_arm_id("/subscriptions/s1")
        group = parse_arm_id("/subscriptions/s1/resourceGroups/RG1")
        assert subscription is not None and group is not None
        self.assertFalse(subscription.is_resource)
        self.assertEqual(subscription.subscription_scope, "/subscriptions/s1")
        self.assertEqual(group.resource_group_scope, "/subscriptions/s1/resourcegroups/rg1")
        self.assertEqual(group.parent, "/subscriptions/s1")

    def test_non_arm_ids_are_not_parsed(self) -> None:
        self.assertIsNone(parse_arm_id("azwappsql100"))
        self.assertIsNone(parse_arm_id("10.0.0.4"))
        self.assertIsNone(parse_arm_id("/tenants/x"))


class KeyTests(unittest.TestCase):
    def test_entity_id_is_deterministic_and_tenant_scoped(self) -> None:
        a = entity_id("t1", "azure", normalize_arm_id(VM))
        b = entity_id("t1", "azure", normalize_arm_id(VM.upper()))
        c = entity_id("t2", "azure", normalize_arm_id(VM))
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_same_display_name_in_two_subscriptions_are_two_entities(self) -> None:
        one = "/subscriptions/s1/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm"
        two = "/subscriptions/s2/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm"
        self.assertNotEqual(entity_id("t", "azure", normalize_arm_id(one)), entity_id("t", "azure", normalize_arm_id(two)))

    def test_assertion_id_varies_by_source(self) -> None:
        self.assertNotEqual(
            assertion_id("t", "s", "ATTACHED_TO", "o", "", "resources_current"),
            assertion_id("t", "s", "ATTACHED_TO", "o", "", "avd_inventory"),
        )

    def test_entity_types(self) -> None:
        self.assertEqual(entity_type_for("Microsoft.Compute/virtualMachines"), "vm")
        self.assertEqual(entity_type_for("microsoft.compute/disks"), "disk")
        self.assertEqual(entity_type_for("microsoft.desktopvirtualization/hostpools"), "host_pool")
        self.assertEqual(entity_type_for("microsoft.web/sites"), "resource")


if __name__ == "__main__":
    unittest.main()
