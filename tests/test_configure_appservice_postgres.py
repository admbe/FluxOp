"""configure_appservice_postgres writes a Key Vault reference, never a secret."""

import contextlib
import importlib
import io
import sys
import types
import unittest
from unittest.mock import MagicMock, patch


def _stub_azure_modules() -> dict[str, types.ModuleType]:
    # The Azure management SDKs are operator-only and not in requirements.txt.
    names = {
        "azure.identity": ["DeviceCodeCredential"],
        "azure.mgmt": [],
        "azure.mgmt.rdbms": [],
        "azure.mgmt.rdbms.postgresql_flexibleservers": ["PostgreSQLManagementClient"],
        "azure.mgmt.rdbms.postgresql_flexibleservers.models": ["FirewallRule"],
        "azure.mgmt.web": ["WebSiteManagementClient"],
        "azure.mgmt.web.models": ["StringDictionary"],
    }
    modules = {}
    for name, attributes in names.items():
        module = types.ModuleType(name)
        for attribute in attributes:
            setattr(module, attribute, MagicMock(name=attribute))
        modules[name] = module
    modules["azure.mgmt.web.models"].StringDictionary = lambda properties: properties
    return modules


class ConfigureAppServicePostgresTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch.dict(sys.modules, _stub_azure_modules())
        patcher.start()
        self.addCleanup(patcher.stop)
        sys.modules.pop("scripts.configure_appservice_postgres", None)
        self.addCleanup(sys.modules.pop, "scripts.configure_appservice_postgres", None)
        self.module = importlib.import_module("scripts.configure_appservice_postgres")

    def _run(self, argv: list[str]) -> tuple[dict, str]:
        web_client = MagicMock()
        web_client.web_apps.get.return_value = MagicMock(
            outbound_ip_addresses="10.0.0.1",
            possible_outbound_ip_addresses="10.0.0.1,10.0.0.2",
        )
        web_client.web_apps.list_application_settings.return_value = MagicMock(
            properties={"EXISTING": "kept"}
        )
        self.module.WebSiteManagementClient = MagicMock(return_value=web_client)
        self.module.PostgreSQLManagementClient = MagicMock()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.module.main(argv)
        written = web_client.web_apps.update_application_settings.call_args.args[2]
        return written, output.getvalue()

    def test_default_writes_the_production_key_vault_reference(self) -> None:
        written, output = self._run([])
        self.assertEqual(
            written["FLUX_OPERATIONAL_DATABASE_URL"],
            "@Microsoft.KeyVault(VaultName=kv-flux-prod;"
            "SecretName=operational-database-url)",
        )
        self.assertEqual(written["EXISTING"], "kept")
        self.assertNotIn("postgresql://", output)

    def test_vault_and_secret_are_configurable(self) -> None:
        written, _ = self._run(["--vault-name", "other-kv", "--secret-name", "pg-url"])
        self.assertEqual(
            written["FLUX_OPERATIONAL_DATABASE_URL"],
            "@Microsoft.KeyVault(VaultName=other-kv;SecretName=pg-url)",
        )


if __name__ == "__main__":
    unittest.main()
