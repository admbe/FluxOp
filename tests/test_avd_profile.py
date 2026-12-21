"""Profile storage collection and attribution (api/avd_profile.py), against
fake Resource Graph and ARM responses in the documented shapes."""

import unittest

from api.avd_profile import (
    account_rows,
    attribute_account,
    collect_profile_shares,
    is_profile_share,
    rightsize_saving,
    tokens,
)

SUB = "00000000-0000-4000-8000-0000000000f1"
ACCOUNT = f"/subscriptions/{SUB}/resourcegroups/vdi/providers/microsoft.storage/storageaccounts/vdiprofiles"
ACCOUNT_BLOB = f"/subscriptions/{SUB}/resourcegroups/vdi/providers/microsoft.storage/storageaccounts/blobonly"


class FakeGraph:
    def __init__(self, accounts):
        self.accounts = accounts
        self.calls = 0

    def query(self, subscription_ids, query):
        self.calls += 1
        assert "storageaccounts" in query
        return self.accounts


class FakeArm:
    def __init__(self, shares):
        self.shares = shares
        self.calls = 0

    def get_list(self, path, *, api_version, params=None, max_pages=20):
        self.calls += 1
        account = path.split("/fileServices/")[0]
        if account not in self.shares:
            raise RuntimeError("HTTP 400: FeatureNotSupportedForAccount")
        if "/shares/" in path:
            # Single-share GET with stats: ARM accepts $expand only here.
            assert params == {"$expand": "stats"}, params
            name = path.rsplit("/shares/", 1)[1]
            share = next(item for item in self.shares[account] if item["name"] == name)
            return [share], False
        assert params is None, "the list endpoint rejects $expand=stats"
        return [dict(item, properties={k: v for k, v in item.get("properties", {}).items() if k != "shareUsageBytes"}) for item in self.shares[account]], False


class CollectTest(unittest.TestCase):
    def test_collects_quota_and_usage_per_share(self):
        arg = FakeGraph([
            {"id": ACCOUNT, "name": "vdiprofiles", "subscriptionId": SUB, "resourceGroup": "vdi", "location": "westus3",
             "sku": "Premium_LRS", "kind": "FileStorage", "tags": {"env": "prod"}},
            {"id": ACCOUNT_BLOB, "name": "blobonly", "subscriptionId": SUB, "resourceGroup": "vdi", "location": "westus3",
             "sku": "Standard_LRS", "kind": "StorageV2", "tags": {}},
        ])
        arm = FakeArm({
            ACCOUNT: [
                {"name": "fslogix-profiles", "properties": {"shareQuota": 5000, "shareUsageBytes": 1844 * 1024 ** 3, "accessTier": "Premium"}},
                {"name": "scratch", "properties": {"shareQuota": 100, "shareUsageBytes": 0}},
            ],
        })
        result = collect_profile_shares(arg, arm, [SUB])
        self.assertEqual(result.accounts, 2)
        self.assertEqual(result.read, 1)
        self.assertEqual(len(result.shares), 2)
        share = result.shares[0]
        self.assertEqual(share["accountName"], "vdiprofiles")
        self.assertEqual(share["provisionedGib"], 5000.0)
        self.assertEqual(share["usedGib"], 1844.0)
        self.assertEqual(share["tags"], {"env": "prod"})
        # The account without a file service is recorded, not fatal.
        self.assertEqual(len(result.errors), 1)
        self.assertIn("blobonly", result.errors[0])
        # 1 accounts query + 1 list + 2 per-share stats for the file account
        # + 2 failed lists for the blob account (the second pass reads it again).
        self.assertEqual(result.calls, 6)

    def test_premium_v2_provisioned_size(self):
        arg = FakeGraph([{"id": ACCOUNT, "name": "v2", "subscriptionId": SUB, "resourceGroup": "vdi", "location": "uksouth", "sku": "PremiumV2_LRS", "kind": "FileStorage"}])
        arm = FakeArm({ACCOUNT: [{"name": "fslogix-vdi", "properties": {"provisionedStorageGib": 10240, "shareUsageBytes": 4352.5 * 1024 ** 3}}]})
        share = collect_profile_shares(arg, arm, [SUB]).shares[0]
        self.assertEqual(share["provisionedGib"], 10240.0)
        self.assertEqual(share["usedGib"], 4352.5)

    def test_bound_on_accounts(self):
        accounts = [{"id": f"{ACCOUNT}{index}", "name": f"a{index}", "subscriptionId": SUB, "resourceGroup": "vdi", "location": "x", "sku": "s", "kind": "k"} for index in range(5)]
        arm = FakeArm({f"{ACCOUNT}{index}": [] for index in range(5)})
        result = collect_profile_shares(FakeGraph(accounts), arm, [SUB], max_accounts=2)
        self.assertTrue(result.truncated)
        self.assertEqual(result.read, 2)

    def test_share_stats_failure_is_not_an_account_failure(self):
        from api.avd_job import profile_run_summary

        class StatsFail(FakeArm):
            def get_list(self, path, *, api_version, params=None, max_pages=20):
                if "/shares/" in path:
                    self.calls += 1
                    raise RuntimeError("HTTP 403: AuthorizationFailure")
                return super().get_list(path, api_version=api_version, params=params, max_pages=max_pages)

        arg = FakeGraph([{"id": ACCOUNT, "name": "vdiprofiles", "subscriptionId": SUB, "resourceGroup": "vdi", "location": "westus3", "sku": "Premium_LRS", "kind": "FileStorage"}])
        arm = StatsFail({ACCOUNT: [{"name": "fslogix-profiles", "properties": {"shareQuota": 5000, "shareUsageBytes": 1}}]})
        result = collect_profile_shares(arg, arm, [SUB])
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.share_errors), 1)
        self.assertIn("fslogix-profiles stats", result.share_errors[0])
        self.assertIsNone(result.shares[0]["usedGib"])
        status, message, detail = profile_run_summary(result)
        self.assertEqual(status, "succeeded")
        self.assertIn("Usage could not be read for 1 share(s)", message)
        self.assertNotIn("account", message.split(".", 1)[1])
        self.assertEqual(len(detail["shareErrors"]), 1)

    def test_a_listing_that_fails_once_is_read_again_after_the_others(self):
        from api.avd_job import profile_run_summary

        class Flaky(FakeArm):
            def __init__(self, shares):
                super().__init__(shares)
                self.order = []

            def get_list(self, path, *, api_version, params=None, max_pages=20):
                if "/shares/" not in path:
                    self.order.append(path.split("/")[-4])
                    if self.order.count("vdiprofiles") == 1 and path.startswith(ACCOUNT + "/"):
                        self.calls += 1
                        raise RuntimeError("<urlopen error [Errno 99] Cannot assign requested address>")
                return super().get_list(path, api_version=api_version, params=params, max_pages=max_pages)

        arg = FakeGraph([
            {"id": ACCOUNT, "name": "vdiprofiles", "subscriptionId": SUB, "resourceGroup": "vdi", "location": "westus3", "sku": "Premium_LRS", "kind": "FileStorage"},
            {"id": ACCOUNT_BLOB, "name": "blobonly", "subscriptionId": SUB, "resourceGroup": "vdi", "location": "westus3", "sku": "Standard_LRS", "kind": "StorageV2"},
        ])
        arm = Flaky({
            ACCOUNT: [{"name": "fslogix-profiles", "properties": {"shareQuota": 5000, "shareUsageBytes": 1}}],
            ACCOUNT_BLOB: [],
        })
        result = collect_profile_shares(arg, arm, [SUB])
        self.assertEqual(arm.order, ["vdiprofiles", "blobonly", "vdiprofiles"])
        self.assertEqual(result.errors, [])
        self.assertEqual(result.read, 2)
        self.assertEqual(len(result.shares), 1)
        self.assertEqual(profile_run_summary(result)[0], "succeeded")

    def test_a_listing_that_fails_twice_is_recorded_once(self):
        arg = FakeGraph([{"id": ACCOUNT_BLOB, "name": "blobonly", "subscriptionId": SUB, "resourceGroup": "vdi", "location": "westus3", "sku": "Standard_LRS", "kind": "StorageV2"}])
        result = collect_profile_shares(arg, FakeArm({}), [SUB])
        self.assertEqual(result.read, 0)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("blobonly", result.errors[0])

    def test_share_list_cut_by_page_cap_is_partial(self):
        from api.avd_job import profile_run_summary

        class Cut(FakeArm):
            def get_list(self, path, *, api_version, params=None, max_pages=20):
                items, _ = super().get_list(path, api_version=api_version, params=params, max_pages=max_pages)
                return items, "/shares/" not in path

        arg = FakeGraph([{"id": ACCOUNT, "name": "vdiprofiles", "subscriptionId": SUB, "resourceGroup": "vdi", "location": "westus3", "sku": "Premium_LRS", "kind": "FileStorage"}])
        arm = Cut({ACCOUNT: [{"name": "fslogix-profiles", "properties": {"shareQuota": 5000, "shareUsageBytes": 1}}]})
        result = collect_profile_shares(arg, arm, [SUB])
        self.assertTrue(result.truncated)
        self.assertTrue(any("cut short" in item for item in result.errors))
        status, message, _detail = profile_run_summary(result)
        self.assertEqual(status, "partial")
        self.assertIn("failed or were incomplete", message)


class AttributionTest(unittest.TestCase):
    POOLS = [
        {"id": "p-erp", "name": "prod-erpfd-uksouth", "location": "uksouth", "resourceGroups": {(SUB, "prod-vdi-uksouth-rg")}},
        {"id": "p-infosys", "name": "prod-infosys-eastus", "location": "eastus", "resourceGroups": {(SUB, "prod-vdi-eastus-rg")}},
        {"id": "p-infsys", "name": "prod-infsys", "location": "uksouth", "resourceGroups": {(SUB, "prod-vdi-uksouth-rg")}},
        {"id": "p-pv", "name": "Prod-PV-WestUS3", "location": "westus3", "resourceGroups": {(SUB, "prod-vdi-westus3-rg")}},
        {"id": "p-mes", "name": "prod-mes-westus3", "location": "westus3", "resourceGroups": {(SUB, "prod-vdi-westus3-rg")}},
        {"id": "p-wfh", "name": "prod-wfh-westus3", "location": "westus3", "resourceGroups": {(SUB, "prod-vdi-westus3-rg")}},
    ]

    def account(self, name, group, location, shares):
        return {"id": f"/subscriptions/{SUB}/resourcegroups/{group}/providers/microsoft.storage/storageaccounts/{name}",
                "name": name, "subscriptionId": SUB, "resourceGroup": group, "location": location, "shareNames": shares}

    def test_tag_wins(self):
        pools, method = attribute_account(self.account("x", "elsewhere", "uksouth", ["fslogix"]), self.POOLS, tag_value="prod-infosys-eastus; p-mes")
        self.assertEqual((pools, method), (["p-infosys", "p-mes"], "tag"))

    def test_resource_group(self):
        pools, method = attribute_account(self.account("prodvdiuksouth", "prod-vdi-uksouth-rg", "uksouth", ["fslogix-vdi", "fslogix-remoteapps"]), self.POOLS)
        self.assertEqual(method, "resource-group")
        self.assertEqual(pools, ["p-erp", "p-infsys"])

    def test_share_name_token(self):
        pools, method = attribute_account(self.account("prodinfosysavdeus", "prod-fslogix-eastus-rg", "eastus", ["fslogix-infosys"]), self.POOLS)
        self.assertEqual((pools, method), (["p-infosys"], "name"))
        # Two-letter token: exact match only.
        pools, method = attribute_account(self.account("prodpvavdwus3", "prod-fslogix-westus3-rg", "westus3", ["fslogix-pv"]), self.POOLS)
        self.assertEqual((pools, method), (["p-pv"], "name"))

    def test_account_name_prefers_same_region(self):
        # 'infsys' in the account name matches prod-infsys; 'infosys' would
        # be the other region and loses.
        pools, method = attribute_account(self.account("prodavdinfsysuks", "prod-fslogix-uksouth-rg", "uksouth", ["fslogix-infosys"]), self.POOLS)
        self.assertEqual(method, "name")
        self.assertEqual(pools, ["p-infsys"])

    def test_unattributed(self):
        pools, method = attribute_account(self.account("corpzerotouchavd", "corp-zerotouch-avd", "westus3", ["images"]), self.POOLS)
        self.assertEqual((pools, method), ([], "unattributed"))

    def test_tokens_and_profile_names(self):
        self.assertEqual(tokens("prod-erpfd-uksouth"), {"erpfd"})
        self.assertEqual(tokens("fslogix-infosys"), {"infosys"})
        self.assertTrue(is_profile_share("fslogix-vdi"))
        self.assertTrue(is_profile_share("vdistoragepoolshare"))
        self.assertFalse(is_profile_share("scratch"))

    def test_account_rows_fold_shares(self):
        rows = account_rows([
            {"accountId": ACCOUNT, "accountName": "vdiprofiles", "sku": "Premium_LRS", "shareName": "fslogix-a", "provisionedGib": 100, "usedGib": 10},
            {"accountId": ACCOUNT, "accountName": "vdiprofiles", "sku": "Premium_LRS", "shareName": "fslogix-b", "provisionedGib": 200, "usedGib": None},
            {"accountId": ACCOUNT_BLOB, "accountName": "blobonly", "sku": "Standard_LRS", "shareName": "scratch", "provisionedGib": 5, "usedGib": 1},
        ])
        by_name = {row["name"]: row for row in rows}
        self.assertEqual(by_name["vdiprofiles"]["provisionedGib"], 300)
        self.assertEqual(by_name["vdiprofiles"]["usedGib"], 10)
        self.assertTrue(by_name["vdiprofiles"]["measured"])
        self.assertTrue(by_name["vdiprofiles"]["profile"])
        self.assertFalse(by_name["blobonly"]["profile"])


class RightsizeTest(unittest.TestCase):
    def test_saving_uses_account_rate_capped_at_list(self):
        # 10,240 GiB provisioned, 4,352 used, $1,935.74 per 30 days: rate
        # $0.189/GiB is under the cap, so target 5,658 GiB saves the rest.
        saving = rightsize_saving(10240, 4352.5, 1935.74, 30, sku="PremiumV2_LRS")
        self.assertAlmostEqual(saving, round((10240 - 4352.5 * 1.3) * (1935.74 / 10240), 2), places=2)
        # A share whose bill is mostly transactions is capped at the list rate.
        capped = rightsize_saving(250, 34.9, 458.64, 30, sku="Premium_ZRS")
        self.assertAlmostEqual(capped, round(150 * 0.20 * 30 / 30.4375, 2), places=2)

    def test_no_saving_cases(self):
        self.assertIsNone(rightsize_saving(1000, 100, 50.0, 30, sku="Standard_LRS"))
        self.assertIsNone(rightsize_saving(1000, None, 50.0, 30, sku="Premium_LRS"))
        self.assertIsNone(rightsize_saving(1000, 100, None, 30, sku="Premium_LRS"))
        self.assertEqual(rightsize_saving(8192, 6877.9, 2435.34, 30, sku="Premium_LRS"), 0.0)


if __name__ == "__main__":
    unittest.main()


class AccountsQueryTests(unittest.TestCase):
    def test_query_never_aliases_a_kql_keyword(self):
        """Resource Graph returned HTTP 400 InvalidQuery for ``project kind = ...``
        on every run (2026-09-20), so the collector had never succeeded."""
        import re
        from api.avd_profile import ACCOUNTS_QUERY

        project = ACCOUNTS_QUERY.split("| project", 1)[1]
        aliases = re.findall(r"(\w+)\s*=", project)
        for reserved in ("kind", "sku", "type", "by", "in", "and", "or", "has", "contains"):
            self.assertNotIn(reserved, aliases, f"{reserved!r} is a KQL keyword and cannot be a project alias")
        self.assertIn("resourceKind", aliases)
        self.assertIn("skuName", aliases)

    def test_share_rows_read_the_new_aliases_and_the_old_keys(self):
        from api.avd_profile import collect_profile_shares

        class Graph:
            def query(self, ids, kql):
                return [{"id": "/subscriptions/s/resourcegroups/vdi/providers/microsoft.storage/storageaccounts/a", "name": "a",
                         "subscriptionId": "s", "resourceGroup": "vdi", "location": "x", "skuName": "Premium_LRS", "resourceKind": "FileStorage", "tags": {}}]

        class Arm:
            def get_list(self, path, api_version=None, params=None):
                return [{"name": "profiles", "properties": {"shareQuota": 100, "shareUsageBytes": 0}}], False

        shares = collect_profile_shares(Graph(), Arm(), ["s"]).shares
        self.assertEqual((shares[0]["sku"], shares[0]["kind"]), ("Premium_LRS", "FileStorage"))

