# Entra authorization and managed-identity ARG access

> **Build stamping.** The running artifact's commit is baked in `version.json` (the deploy workflow, stamps `frontend/dist/version.json` + `version.json` from `GITHUB_SHA`) and resolved as `settings.build_commit` (`api/config.py: _resolve_build_commit()`). Verify with `GET /api/health` (`commit`) and `GET /api/session` (`build: {version, commit}`); the UI surfaces it in the Shell header chip + footer. The deploy workflow also reapplies additive safety-net keys (`FLUX_HOST`, `FLUX_PORT`, `WEBSITE_SKIP_RUNNING_KUDUAGENT`, `FLUX_AUTH_MODE`) so auth and hosting recover after any settings wipe.

Flux separates user authorization from Azure service authorization.

| Flow | Identity | Mechanism |
|---|---|---|
| User → Flux | Microsoft Entra user or group | App Service Authentication and `X-MS-CLIENT-PRINCIPAL` |
| Flux → Azure Resource Graph and Advisor | App Service managed identity (runtime) | `ManagedIdentityCredential` and Azure RBAC |
| Flux → Cost Management | App Service managed identity (runtime) | `ManagedIdentityCredential` and `Microsoft.CostManagement/*/read` |
| Flux → Microsoft Graph (an optional feature users) | App Service managed identity (runtime) | `ManagedIdentityCredential` and Graph application permissions (section 4a) |
| Deploy pipeline → App Service | Deployer identity (a managed identity on the CI runner, or a federated identity) | `az login --identity` in the deploy workflow, or Workload Identity Federation |

### Why three planes — plus optional job identities

* **Auth plane — the Flux app registration (`<auth-app-id>`) — proves WHO you are.** An Entra app registration that App Service Authentication uses as its audience and that defines the `Flux.Reader` / `Flux.Admin` app roles. It holds no Azure RBAC, by design. If it breaks, users cannot sign in, but the app can still read Azure.
* **Runtime plane — the App Service's system-assigned managed identity (`<runtime-mi-client-id>`) — proves WHAT the app can read.** It holds the read roles in [RBAC](#rbac--which-scope-each-identity-can-touch) and the Microsoft Graph application permissions in section 4a. It has no sign-in; the app gets tokens from the Instance Metadata Service (IMDS). If it breaks, sign-in works but data planes return `403` or empty.
* **Deployer plane — `Website Contributor` on the Web App only.** Prefer an identity without a secret: a managed identity on the CI runner (`az login --identity`) or a federated credential (OIDC). It deploys the zip package and applies settings additively; operator actions (restart, WebJob runs) can run from the same identity through the operations workflow. It never needs data-plane roles.
* **Monitor (optional) — a read-only service principal** for health probes and the operations endpoints. `Reader` on the subscription plus scoped storage and Key Vault reads. To call `GET /api/operations/pipeline` with its own token it needs the `Flux.Admin` app role assignment on the Flux app registration. Do not give it `Website Contributor`; operator writes belong to the deployer identity.
* **Export provisioner (optional, one-shot)** — an identity with `Cost Management Contributor` used only to create the FOCUS exports. It is not part of the Flux runtime; delete it once the exports exist, and they continue without it.

If the app registration and the App Service share a display name, they are still **different planes** (`servicePrincipalType` `Application` versus `ManagedIdentity`). Do not migrate RBAC between them — see "Don't conflate" below.

```mermaid
flowchart LR
    User["Entra user"] --> Entra["Microsoft Entra ID"]
    Entra --> EasyAuth["App Service Authentication (Flux app registration)"]
    EasyAuth -->|X-MS-CLIENT-PRINCIPAL| API["Flux API"]
    API --> Roles["Flux.Reader or Flux.Admin — via app roles"]

    Runtime["Flux runtime — system-assigned MI"] --> ARM["Azure management token (IMDS)"]
    ARM --> ARG["Resource Graph · Advisor · Policy"]
    ARM --> Cost["Cost Management"]
    RBAC["FinOps Platform Reader + scoped roles"] -.-> ARM

    Deployer["Deployer identity — managed or federated"] --> Deploy["App Service zip deploy + appsettings"]

    Monitor["Monitor SP — scoped reader"] -.-> ARM
```

### Identities to create

| Purpose | Type | How it authenticates |
|---|---|---|
| **Runtime reader** | System-assigned managed identity on the App Service | No secret — `ManagedIdentityCredential` via IMDS. `az ad app show --id <runtime-mi-client-id>` errors `Resource does not exist`; it is not an app registration. |
| **Auth plane only** | App registration (Entra application) + its enterprise application | No Azure credential — App Service Authentication validates user tokens against this `appId` as the audience. Owns the `Flux.Reader` / `Flux.Admin` app roles. |
| **Deploy** | User-assigned managed identity on the CI runner, or a federated identity | No secret. `Website Contributor` on the Web App. |
| **Ops monitor (optional)** | App registration / service principal | Holds the `Flux.Admin` app role assignment on the Flux app registration when it calls the operations endpoints. |

Federated credentials (when the deployer uses OIDC) take the form:

| Field | Value |
|---|---|
| Issuer | The CI system's OIDC issuer (for example `https://<git-host>`) |
| Subject | The repository and ref the pipeline runs from (for example `repo:<owner>/<repo>:ref:refs/heads/main`) |
| Audience | `api://AzureADTokenExchange` |

### RBAC — which scope each identity can touch

Scope grants by subscription id or management-group id, never by display name (several subscriptions can share a name). List what an identity holds with `az role assignment list --assignee <client-id> --all`, signed in as an administrator, not as the identity.

| Identity | Role | Scope | Note |
|---|---|---|---|
| **Runtime MI** | `FinOps Platform Reader` *(custom: `Microsoft.CostManagement/*/read` + `Microsoft.ResourceGraph/resources/read`)* | `/providers/Microsoft.Management/managementGroups/<management-group-id>` | Management-group-wide Cost and Graph read; inherits to every subscription below, so no per-subscription grants. |
| | `Log Analytics Reader` | `…/providers/Microsoft.OperationalInsights/workspaces/<workspace>` | Runtime log queries (memory telemetry, SQL guest signals). |
| | `Reader` + `Storage Blob Data Reader` | `…/storageAccounts/<cost-export-account>` | Reads the cost export container(s). |
| | `Key Vault Secrets User` (vault-scoped) | `…/vaults/<flux-key-vault>` | Reads `FLUX_*` secrets. |
| | `Storage Blob Data Contributor` | `…/storageAccounts/<backup-account>` | Writes snapshots and backup blobs. |
| **Monitor SP** | `Reader` | `/subscriptions/<subscription-id>` | Subscription-wide read for health and the operations endpoints. |
| | `Storage Blob Data Reader` | `…/storageAccounts/<cost-export-account>` | Validates cost blobs. |
| | `Key Vault Secrets User` (secret-scoped) | `…/vaults/<flux-key-vault>/secrets/<secret-name>` | Least privilege: one secret, not the vault. |
| **Deployer** | `Website Contributor` | `…/sites/<web-app>` | Zip deploy, additive `az webapp config appsettings set`, operator actions. `Contributor` is not needed. |
| **Auth app registration** | — | — | No RBAC. Entra app roles only (`Flux.Reader` → read-only, `Flux.Admin` → read + Integrations/sync). Auth is `X-MS-CLIENT-PRINCIPAL`, not ARM. |

> **Don't conflate the app registration and the runtime identity.** The app registration has **no Azure RBAC**: moving the runtime's management-group `FinOps Platform Reader` onto it gives the sign-in plane tenant-wide Cost/Graph read and vault access and leaves the App Service identity with nothing (sign-in works, data goes red). The runtime identity has **no app roles**: deleting the app registration breaks sign-in.

## 1. Configure Microsoft Entra app roles

On the app registration used by App Service Authentication (`<auth-app-id>`), define:

| Display name | Value | Allowed member types |
|---|---|---|
| Flux Reader | `Flux.Reader` | Users/Groups |
| Flux Administrator | `Flux.Admin` | Users/Groups |

Assign users or groups through its enterprise application.

Flux maps:

- `Flux.Reader` to read-only application access;
- `Flux.Admin` to read access plus Azure integration configuration and synchronization.

Role values can be replaced or extended with comma-separated app-role values or group object IDs:

```text
FLUX_ENTRA_ADMIN_ASSIGNMENTS=Flux.Admin,<admin-group-object-id>
FLUX_ENTRA_READER_ASSIGNMENTS=Flux.Reader,<reader-group-object-id>
```

## 2. Enable App Service Authentication

In the Web App:

1. Open **Authentication**.
2. Add Microsoft as the identity provider using the Flux app registration (`<auth-app-id>`).
3. Require authentication.
4. Redirect unauthenticated browser requests to Microsoft.
5. Restrict the issuer to the expected tenant (`<tenant-id>`).
6. Configure the app so untrusted traffic cannot bypass the App Service authentication layer.

Application settings:

```text
FLUX_AUTH_MODE=entra
FLUX_ENTRA_TENANT_ID=<tenant-id>
FLUX_ENTRA_ADMIN_ASSIGNMENTS=Flux.Admin
FLUX_ENTRA_READER_ASSIGNMENTS=Flux.Reader
FLUX_AUTH_LOGIN_PATH=/.auth/login/aad
FLUX_AUTH_LOGOUT_PATH=/.auth/logout
```

App Service validates the user token and injects a Base64-encoded claims document in `X-MS-CLIENT-PRINCIPAL`. Flux:

1. decodes the document;
2. validates the tenant claim when `FLUX_ENTRA_TENANT_ID` is configured;
3. maps role and group claims;
4. returns the resolved session from `/api/session`;
5. enforces reader/admin dependencies on API routes.

The frontend hides Integrations from readers, but the API authorization checks are the security boundary.

## 3. Enable managed identity

### System-assigned (runtime)

Turn on the Web App's system-assigned identity and read its ids:

```powershell
az webapp identity assign --name <web-app> -g <resource-group>
az webapp identity show --name <web-app> -g <resource-group>   # principalId, and the clientId via az ad sp show
```

Leave `FLUX_MANAGED_IDENTITY_CLIENT_ID` (and `AZURE_CLIENT_ID`, its fallback) unset so `ManagedIdentityCredential` picks the system-assigned identity.

Verify: `az role assignment list --assignee <runtime-mi-client-id> --all` shows the runtime roles above.

### User-assigned

A user-assigned identity attached to the site only for deployment (for example a federated pipeline identity) is not used at runtime and must not be referenced by `FLUX_MANAGED_IDENTITY_CLIENT_ID`.

If the runtime itself uses a user-assigned identity, or several are assigned, set:

```text
FLUX_MANAGED_IDENTITY_CLIENT_ID=<user-assigned-client-id>
```

This explicitly selects which user-assigned identity the app uses. With only the system-assigned identity, don't set it.

## 4. Grant Azure Resource Graph access

Grant the runtime identity `FinOps Platform Reader` on the management group that contains the subscriptions Flux reports on (it covers `Microsoft.ResourceGraph/resources/read` and Cost Management read for every subscription below it), plus `Log Analytics Reader` on the workspace. No per-subscription `Reader` is needed under that management group.

For a subscription outside the management group, grant:

```powershell
az role assignment create `
  --assignee-object-id <runtime-mi-object-id> `
  --assignee-principal-type ServicePrincipal `
  --role Reader `
  --scope /subscriptions/<subscription-id>
```

For another management group, assign `FinOps Platform Reader` there instead of per subscription. The custom role includes:

```text
Microsoft.CostManagement/*/read
Microsoft.ResourceGraph/resources/read
```

Flux also uses scoped grants: `Reader` + `Storage Blob Data Reader` on the cost export storage account, `Key Vault Secrets User` on the Flux key vault, `Storage Blob Data Contributor` on the backup storage account. Keep this read-only — Flux does not create budgets, exports, reservations, or Azure resources.

RBAC assignments can take several minutes to propagate.

## 4a. Microsoft Graph application permissions (an optional feature)

runtime managed identity with a token for `https://graph.microsoft.com/.default`. These are app role assignments on the
Microsoft Graph service principal, not Azure RBAC, so `az role assignment list` does not show them.

| Application permission | Used for |
|---|---|
| `User.Read.All` | `GET /v1.0/users`: identity, licence and report fields |
| `AuditLog.Read.All` | `signInActivity.lastSignInDateTime`, the last interactive sign-in |
| `Organization.Read.All` | `GET /v1.0/subscribedSkus`: SKU part numbers and units |

To verify:

```powershell
az rest --method GET `
  --url "https://graph.microsoft.com/v1.0/servicePrincipals/<runtime-mi-object-id>/appRoleAssignments" `
  --query "value[].{role:appRoleId, resource:resourceDisplayName, created:createdDateTime}"
```

Expect three assignments on `Microsoft Graph`. `appRoleId` is a GUID; list the names with
`az ad sp show --id 00000003-0000-0000-c000-000000000000 --query "appRoles[].{id:id, value:value}"`. Managed identity
tokens are cached, so a new grant can take several hours to reach the job.

## 5. Select the provider

In **Integrations**:

1. add the tenant and subscription scopes;
2. select **App Service managed identity** (the system-assigned identity needs no client ID);
3. save;
4. synchronize.

Flux obtains a token for:

```text
https://management.azure.com/.default
```

via `ManagedIdentityCredential` (IMDS) from the runtime identity. It then submits paginated Resource Graph requests for resources and active Advisor recommendations, followed by subscription-scoped Cost Management Query requests for actual and amortized month-to-date cost. No client secret or user access token is stored.

## 6. Local development

Keep:

```text
FLUX_AUTH_MODE=mock
```

Authenticate Azure PowerShell:

```powershell
Connect-AzAccount
```

Select **Local Azure PowerShell context** in Integrations.

For controlled authorization tests, set `FLUX_AUTH_MODE=entra` and send a locally generated `X-MS-CLIENT-PRINCIPAL` header. Never accept such client-supplied headers on a production route that bypasses Easy Auth.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `401` from Flux | Entra mode is enabled but App Service did not inject a principal (check the auth app registration is configured as the site's identity provider). |
| `403` with role message | User is authenticated but has no mapped Flux role (`Flux.Reader`/`Flux.Admin` not assigned to the user or a group). |
| Tenant mismatch | `FLUX_ENTRA_TENANT_ID` does not match the principal's tenant claim. |
| Managed identity token failure | System-assigned identity not enabled, or `FLUX_MANAGED_IDENTITY_CLIENT_ID` set to the wrong user-assigned identity. Clear it for the system identity. |
| ARG `403` | The runtime identity lacks `FinOps Platform Reader` / `Reader` at management group, subscription or scope. |
| Empty ARG result | The runtime identity can authenticate but its scope excludes the configured subscriptions (check management-group inheritance). |
| Cost `403` | The runtime identity lacks `Microsoft.CostManagement/*/read` (the custom `FinOps Platform Reader`). Check the management-group grant. |
| Cost `429` | Cost Management throttled the query; Flux retries, preserves completed scopes, and retains previous successful scopes. |
| Graph `403` `Authorization_RequestDenied` | The runtime identity lacks the Graph application permission for that call (section 4a), or the grant is newer than its cached token. |
| Graph `403` on `signInActivity` only | `AuditLog.Read.All` is missing; reading sign-in activity also needs a Microsoft Entra ID P1 or P2 tenant. |

## Deployment and observability

- **Deploy stamping is the build source of truth.** The deploy workflow's "Stamp build version" step writes `version.json` (`frontend/dist/version.json` + `version.json`) from `GITHUB_SHA`; `settings.build_commit` hydrates from it. The additive `az webapp config appsettings set` step reapplies safety-net keys (`FLUX_HOST=0.0.0.0`, `FLUX_PORT=8000`, `WEBSITE_SKIP_RUNNING_KUDUAGENT=false`, `FLUX_AUTH_MODE=entra`) so a destructive settings wipe self-heals on the next deploy. Never read-modify-write App Service settings through `GET .../config/appsettings`, which can return `{}` while settings exist; use `POST .../config/appsettings/list`.
- **What is deployed:** the App Service runs `python app.py` on `0.0.0.0:8000` (`WEBSITE_RUN_FROM_PACKAGE=1`, `PYTHONPATH` vendored), with `FLUX_SYNC_WORKER_MODE=embedded` (the sync worker runs as a thread in the web process; the continuous `flux-sync-worker` WebJob is not used). Local development defaults to port `8765`; optional Rill is `8786`. DuckDB is single-writer (`writer.lock`/WAL): run `CHECKPOINT` before copying a database file.
- **Verify the build:** `curl https://<flux-host>/api/health` → `commit`; `GET /api/session` → `build` + `dataCurrency`; the UI Shell header chip (click-to-copy) and footer show `v<version> · <commit>`.
