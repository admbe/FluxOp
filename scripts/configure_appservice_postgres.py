"""Point FluxFinOps at the PostgreSQL operational database.

FLUX_OPERATIONAL_DATABASE_URL is set as a Key Vault reference, never as a
plaintext connection string: the credential stays in Key Vault and the app
setting (visible to anyone who can read the site config) holds only the
reference. The secret itself must already exist in the vault, and the site's
managed identity needs "get" on its secrets. The PostgreSQL firewall is
opened to the site's outbound addresses.
"""

from __future__ import annotations

import argparse
import os

from azure.identity import DeviceCodeCredential
from azure.mgmt.rdbms.postgresql_flexibleservers import PostgreSQLManagementClient
from azure.mgmt.rdbms.postgresql_flexibleservers.models import FirewallRule
from azure.mgmt.web import WebSiteManagementClient
from azure.mgmt.web.models import StringDictionary


TENANT_ID = os.getenv("FLUX_AZURE_TENANT_ID", "82a0b114-bdee-4ad4-a08e-01e6c4a7f6dd")
SUBSCRIPTION_ID = os.getenv("FLUX_AZURE_SUBSCRIPTION_ID", "1c8d9c2e-f52c-4659-ac31-fbc3d74959d2")
RESOURCE_GROUP = os.getenv("FLUX_APP_RESOURCE_GROUP", "prod-example-westus3-rg")
WEB_APP_NAME = os.getenv("FLUX_APP_NAME", "FluxFinOps")
POSTGRES_SERVER = os.getenv("FLUX_POSTGRES_SERVER_NAME", "pg-flux-prod")

DEFAULT_VAULT_NAME = "kv-flux-prod"
DEFAULT_SECRET_NAME = "operational-database-url"


def key_vault_reference(vault_name: str, secret_name: str) -> str:
    return f"@Microsoft.KeyVault(VaultName={vault_name};SecretName={secret_name})"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault-name", default=DEFAULT_VAULT_NAME)
    parser.add_argument("--secret-name", default=DEFAULT_SECRET_NAME)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    reference = key_vault_reference(args.vault_name, args.secret_name)
    credential = DeviceCodeCredential(tenant_id=TENANT_ID)

    web_client = WebSiteManagementClient(credential, SUBSCRIPTION_ID)
    postgres_client = PostgreSQLManagementClient(credential, SUBSCRIPTION_ID)

    site = web_client.web_apps.get(RESOURCE_GROUP, WEB_APP_NAME)
    outbound_ips = [ip.strip() for ip in (site.outbound_ip_addresses or "").split(",") if ip.strip()]
    possible_outbound_ips = [ip.strip() for ip in (site.possible_outbound_ip_addresses or "").split(",") if ip.strip()]
    firewall_rules = []
    firewall_rules.extend(outbound_ips)
    firewall_rules.extend(possible_outbound_ips)

    # list_application_settings is the POST .../appsettings/list call, which
    # returns the real values; a GET returns an empty set and would wipe them.
    settings = web_client.web_apps.list_application_settings(RESOURCE_GROUP, WEB_APP_NAME)
    properties = dict(settings.properties or {})
    properties["FLUX_OPERATIONAL_DATABASE_URL"] = reference
    web_client.web_apps.update_application_settings(
        RESOURCE_GROUP,
        WEB_APP_NAME,
        StringDictionary(properties=properties),
    )

    for index, ip in enumerate(dict.fromkeys(firewall_rules)):
        rule_name = f"allow-{index:02d}"
        postgres_client.firewall_rules.begin_create_or_update(
            RESOURCE_GROUP,
            POSTGRES_SERVER,
            rule_name,
            FirewallRule(start_ip_address=ip, end_ip_address=ip),
        ).result()

    print(
        {
            "webApp": WEB_APP_NAME,
            "resourceGroup": RESOURCE_GROUP,
            "postgresServer": POSTGRES_SERVER,
            "configuredOutboundCount": len(dict.fromkeys(firewall_rules)),
            "appSetting": "FLUX_OPERATIONAL_DATABASE_URL",
            "keyVaultReference": reference,
        }
    )


if __name__ == "__main__":
    main()
