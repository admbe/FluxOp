# Entra authorization and managed-identity ARG access

> **Build `2.0.0`** — the running artifact's commit is baked in `version.json` (`.gitea/workflows/deploy.yml` stamps `frontend/dist/version.json` + `version.json` from `GITHUB_SHA`) and resolved as `settings.build_commit` (`api/config.py: _resolve_build_commit()`). Verify with `GET /api/health` (`commit`) and `GET /api/session` (`build: {version, commit}`); the UI surfaces it in the Shell header chip + footer. `deploy.yml` additive safety-net keys (`FLUX_HOST`, `FLUX_PORT`, `WEBSITE_SKIP_RUNNING_KUDUAGENT`, `FLUX_AUTH_MODE`) restore auth/hosting after any settings wipe.

Flux separates user authorization from Azure service authorization.

| Flow | Identity | Mechanism |
|---|---|---|
| User → Flux | Microsoft Entra user or group | App Service Authentication and `X-MS-CLIENT-PRINCIPAL` |
| Flux → Azure Resource Graph and Advisor | App Service managed identity (`FluxFinOps` runtime `b201…`) | `ManagedIdentityCredential` and Azure RBAC |
| Flux → Cost Management | App Service managed identity (`FluxFinOps` runtime `b201…`) | `ManagedIdentityCredential` and `Microsoft.CostManagement/*/read` |
| Flux → Microsoft Graph (an optional feature users) | App Service managed identity (`FluxFinOps` runtime `b201…`) | `ManagedIdentityCredential` and Graph application permissions (section 4a) |
| Flux → App Service deploy | `ci-prod` runner identity (`prod-ci-runner-westus3-id`, client `554a1f09…`) — ADO stays federated until cutover | `az login --identity` in `.gitea/workflows/deploy.yml` / Workload Identity Federation (ADO) |

### Why three planes — plus two job identities

* **Auth plane — `FluxFinOps` (`e0d7…`) — proves WHO you are.** Entra App Registration that owns App Service Authentication and defines `Flux.Reader` / `Flux.Admin` app roles. No Azure RBAC — by design. If this breaks, users can't log in, but the app can still read Azure.
* **Runtime plane — `FluxFinOps` (`b201…`) — proves WHAT the app can read.** System-assigned managed identity of the `FluxFinOps` App Service. Holds `FinOps Platform Reader` on the management group, `Log Analytics Reader`, scoped Storage/KV/BLOB roles, and the Microsoft Graph application permissions `User.Read.All`, `AuditLog.Read.All` and `Organization.Read.All` (section 4a). No login — the app gets tokens via Instance Metadata Service (IMDS). If this breaks, login works but data planes go `403`/empty.
* **Deployer plane — two identities, same scope, different auth:**
  * `flux-git-deployer` (`047ed09e…` / `60ba123c…`) — **deleted 2026-09-11**, after the first successful Gitea Actions deploy (run 22). It was an Entra app with a client secret (`git-20260814`) and `Website Contributor` on the App Service, used from `owner/flux` and last signed in 2026-08-25. Its role assignment was removed first. The app can be restored from Entra deleted items until 2026-10-11, and the `AZURE_CLIENT_SECRET` copy in `owner/flux` no longer works. Deploys now sign in as the `ci-prod` runner identity (below).
  * `id-flux-cicd` (`0a843f62…` / `c4c2d5b…`, UAMI in `prod-example-westus3-rg`) — federated OIDC, used **only by ADO** (`flux-prod-wif`). Its role and both federated credentials (`azure-devops-fluxfinops`, and `gitea-flux-main` trusting `owner/flux` on `git.example.com`) were removed on 2026-09-11; delete the identity once the Azure DevOps pipelines are off. No secret. ADO has no free minutes right now, so Gitea is the active deployer.
* **Monitor — `Flux-FinOps-Monitor` (`dbfb…`)** — ops health/probe. `Reader` on the sub + scoped storage and Key Vault reads. **Read-only since 2026-09-11:** its `Website Contributor` on `FluxFinOps` was removed. The Azure activity log (2026-07-28 to 2026-09-01, all from 69.114.190.60) had shown that role in real use: app settings writes, WebJob runs and deletes, stop, start and restart, and 87 publish profile downloads. Those operator actions now run through `.gitea/workflows/operate.yml` on `ci-prod`. Also the **only** SP that holds the `Flux.Admin` (`e133112a…`) appRoleAssignment against `FluxFinOps (e0d7…)` — that's why `flux.example.com/api/operations/pipeline` with its token works.
* **Export provisioner — `Flux-FinOps-Export-Provisioner` (`95a3…`) — deleted 2026-08-14.** Was a one-shot provisioner for 13 Focus exports (`focus-daily` + 12 backfills) on `stfluxexample`. Had no credentials at delete, exports continue without it. Not part of Flux runtime.

Two objects both called `FluxFinOps` are **intentionally different planes** (`e0d7…` auth app vs `b201…` system MI). Do not migrate RBAC between them — see "Don't conflate" below.

```mermaid
flowchart LR
    User["Entra user"] --> Entra["Microsoft Entra ID"]
    Entra --> EasyAuth["App Service Authentication (FluxFinOps e0d7…)"]
    EasyAuth -->|X-MS-CLIENT-PRINCIPAL| API["Flux API"]
    API --> Roles["Flux.Reader or Flux.Admin — via e0d7… app roles"]

    Runtime["FluxFinOps runtime — system MI b201…"] --> ARM["Azure management token (IMDS)"]
    ARM --> ARG["Resource Graph · Advisor · Policy"]
    ARM --> Cost["Cost Management"]
    RBAC["FinOps Platform Reader + scoped roles"] -.-> ARM

    RunnerMI["ci-prod runner identity 554a… — managed identity"] --> GiteaDeploy["Gitea Actions deploy.yml (az login --identity)"]
    GiteaDeploy --> Deploy["App Service zip deploy + appsettings"]
    ADOMI["id-flux-cicd 0a84… — federated ADO"] --> ADOWIF["ADO Workload Identity Federation"]
    ADOWIF --> Deploy

    Monitor["Flux-FinOps-Monitor dbfb… — scoped reader"] -.-> ARM
```

### Live identities (verified 2026-08-14)

Source: `az ad sp list --filter "startswith(displayName,'Flux') or startswith(displayName,'flux')"` as `admin@example.com` after `az login` + `az role assignment list` + `az identity federated-credential list` — 01:27 dump, plus Focus-exports `01:40` verification and `flux-git-deployer` creation (01:40–05:56).

| Purpose | Entra name / Type | AppId / ClientId | ObjectId / PrincipalId | How it authenticates |
|---|---|---|---|---|
| **Runtime reader** | `FluxFinOps` — **ManagedIdentity** (System-assigned on App Service) | `b201a36f-03cc-4401-aaaa-f7e463d03c60` | `0b0fe63c-4e58-4ea9-a3d3-ca89058b2c50` | No secret — `ManagedIdentityCredential` via IMDS. `az ad app show --id b201…` correctly errors `Resource does not exist` (it is not an App Registration). |
| **Auth plane only** | `FluxFinOps` — **Application** (App Registration, Entra app) | `e0d7be4c-c2c7-4ed7-a7cb-a7ddc084145a` | `2025b520-af0c-4423-ac53-e717cf847889` | No Azure credential — App Service Easy Auth validates user tokens against this `appId` as the audience. Owns `Flux.Reader` / `Flux.Admin` app roles. |
| **Deploy — Gitea** | `prod-ci-runner-westus3-id` — **ManagedIdentity** (User-assigned, `prod-ci-westus3-rg`, EaC `prod-ci`) | `554a1f09-0b5b-485a-ab52-a318fff251ca` | `bc650ffe-40d1-4d0b-add1-33c97c920ec4` | No secret. `Website Contributor` on `FluxFinOps`, used by `deploy.yml` and `operate.yml` on `flux-ci-prod`. Replaced `flux-git-deployer` (`047ed09e…`), deleted 2026-09-11. |
| **Deploy — ADO (reserved)** | `id-flux-cicd` — **ManagedIdentity** (User-assigned, `prod-example-westus3-rg`, westus3) | `0a843f62-a762-487f-a0db-68131545f8de` | `c4c2d5b1-63ae-4e07-a3a3-fb69c39efc14` | No secret. No role and no federated credential since 2026-09-11; delete once the Azure DevOps pipelines are off. |
| **Ops monitor** | `Flux-FinOps-Monitor` — **Application** | `dbfb763c-b853-45cb-a187-9e69d0dcc54c` | `0050b553-9273-40a6-ac53-ccf4012c3dcc` | No stored secret shown at last dump; also holds the `Flux.Admin` (`e133112a…`) appRoleAssignment against `e0d7…` — required for `flux.example.com/api/operations/pipeline` with this SP's token. |
| **Deleted 2026-08-14** | `Flux-FinOps-Export-Provisioner` — **Application** (deleted) | `95a34868-7c3b-4d56-a243-6ab7adc1b790` *(deleted)* | `7a25ad83-6915-4f93-a8e3-fe40fda09273` *(orphaned SP)* | Was one-shot provisioner — created 13 Focus exports on `stfluxexample`, had no credentials at delete. |

**Orphans / deduped `Flux-FinOps-Monitor` (already cleaned — do not recreate):**

| DisplayName | Id | State | Action |
|---|---|---|---|
| `Flux-FinOps-Monitor` old cert | `3e6776da-c793-4c85-a2ab-c0459d513dee` | Gone — `does not exist` | `az ad sp delete --id 3e677…` (had `Flux-Gitea-Deployer` cert double-provisioned). |
| Duplicate by objectId | `633ea23e-41af-4653-a8a0-4284b9de3583` | Gone/disabled | `az ad sp update --id 633e… --set accountEnabled=false`, awaiting purge. |
| `Flux-FinOps-Export-Provisioner` | `95a3…` / `7a25ad…` | Deleted 2026-08-14 | Blank credentials, 13 exports remain — verified before delete. |

**Federation detail (ADO MI only; both credentials removed 2026-09-11):**

| Federated credential name | Issuer | Subject | Audience |
|---|---|---|---|
| `azure-devops-fluxfinops` | `https://login.microsoftonline.com/82a0b114-bdee-4ad4-a08e-01e6c4a7f6dd/v2.0` | `/eid1/c/pub/t/<tenant>/a/<app>/sc/007bbb3d-d46c-47c1-a8db-298855b41217/61ee4f50-1675-49ea-ad73-2ee221c0baaf` | `api://AzureADTokenExchange` |
| `git-flux-main` | `https://git.example.com` | `repo:owner/flux:ref:refs/heads/main` | `api://AzureADTokenExchange` |

`git-flux-main` is the `git` standard name (was `gitea-flux-main` before 2026-08-14). Created 2026-08-12; verified `az identity federated-credential list --identity-name id-flux-cicd`. The Gitea deploy doesn't use it: `deploy.yml` signs in as the `ci-prod` runner identity.

### RBAC — which scope each identity can touch

Scopes are subscriptionId-qualified — never rely on displayName (`Production` appears 6×). Authoritative from the 01:27 `az role assignment list --assignee … --all` dump (run after `az login` as you, not as the SP).

| Identity | Role | Scope | Note |
|---|---|---|---|
| **Runtime `b201…` (6 grants)** | `FinOps Platform Reader` *(custom: `Microsoft.CostManagement/*/read` + `Microsoft.ResourceGraph/resources/read`)* | `/providers/Microsoft.Management/managementGroups/82a0b114-bdee-4ad4-a08e-01e6c4a7f6dd` | MG-wide Cost/Graph read — why runtime answers tenant-wide without per-sub grants. |
| | `Log Analytics Reader` | `…/resourceGroups/prod-monitoring-westus3-rg/providers/Microsoft.OperationalInsights/workspaces/prod-monitoring-westus3-law` | Runtime log queries. |
| | `Reader` + `Storage Blob Data Reader` | `…/storageAccounts/stfluxexample` | Reads `cost-management` container + `prod-flux-westus3sa/blobServices/default/containers/cost-management` (and `fluxfinopsbackup` for inventory). |
| | `Key Vault Secrets User` (vault-scoped) | `…/vaults/kv-flux-prod` | Reads `FLUX_*` secrets; Monitor `dbfb…` is scoped to single secret `agent-database-url` instead. |
| | `Storage Blob Data Contributor` | `…/storageAccounts/fluxfinopsbackup` | Writes snapshots / backup blobs. |
| | `Reader` (second `Reader` above is Blob Reader) | `…/storageAccounts/stfluxexample` | Storage account itself. |
| **Monitor `dbfb…` (4 grants)** | `Reader` | `/subscriptions/1c8d9c2e…` | Sub-wide read for health / `flux.example.com/api/operations/pipeline`. |
| | `Website Contributor` | `…/sites/FluxFinOps` | Read site config / restart — not deploy (`Contributor` would deploy). |
| | `Storage Blob Data Reader` | `…/storageAccounts/stfluxexample` | Validates cost blobs. |
| | `Key Vault Secrets User` (secret-scoped) | `…/vaults/kv-flux-prod/secrets/agent-database-url` | Least-privilege vs runtime's vault-wide. |
| **Gitea deployer `prod-ci-runner-westus3-id` `bc65…` (1 grant here)** | `Website Contributor` | `…/sites/FluxFinOps` | `deploy.yml` zip deploy + additive `az webapp config appsettings set`, and `operate.yml`. Also `AcrPull` on `prodciwestus3acr` (EaC). Replaced `flux-git-deployer` `047e…`, deleted 2026-09-11. |
| **ADO deployer `0a84…` MI (no grants)** | — | — | `Website Contributor` on `…/sites/FluxFinOps` and both federated credentials removed 2026-09-11. Delete the identity once the Azure DevOps pipelines are off. |
| **Auth `e0d7…` (0 grants)** | — | — | Correct — Entra app roles only (`Flux.Reader` → read-only, `Flux.Admin` → read + Integrations/sync). Auth is `X-MS-CLIENT-PRINCIPAL`, not ARM. |
| **Deleted `95a3…` (was 4, now orphaned)** | `Cost Management Contributor` etc on `1c8d…` / `stfluxexample` | `1c8d…` | Was broader than Reader (provisioning). Assignments orphaned at delete — clean up after 30d if the 13 Focus exports remain stable. |

> **Don't conflate the two `FluxFinOps`.** `e0d7…` has **0 Azure RBAC** — migrating `b201…`'s MG `FinOps Platform Reader` onto it gives the login plane tenant-wide Cost/Graph read + vault access and leaves the App Service MI with nothing (login works, data goes red). `b201…` has **no App Roles** — deleting `e0d7…` breaks login. Same `displayName` by history, different `servicePrincipalType` (`Application` vs `ManagedIdentity`).


## 1. Configure Microsoft Entra app roles

On the app registration used by App Service Authentication (`FluxFinOps` `e0d7be4c…`, enterprise app `2025b520…`), define:

| Display name | Value | Allowed member types |
|---|---|---|
| Flux Reader | `Flux.Reader` | Users/Groups |
| Flux Administrator | `Flux.Admin` | Users/Groups |

Assign users or groups through the enterprise application (`2025b520…`).

Flux maps:

- `Flux.Reader` to read-only application access;
- `Flux.Admin` to read access plus Azure integration configuration and synchronization.

Role values can be replaced or extended with comma-separated app-role values or group object IDs:

```text
FLUX_ENTRA_ADMIN_ASSIGNMENTS=Flux.Admin,<admin-group-object-id>
FLUX_ENTRA_READER_ASSIGNMENTS=Flux.Reader,<reader-group-object-id>
```

## 2. Enable App Service Authentication

In the Web App (`FluxFinOps`, `prod-example-westus3-rg`):

1. Open **Authentication**.
2. Add Microsoft as the identity provider using the Flux auth app (`FluxFinOps` `e0d7be4c…` / `2025b520…`).
3. Require authentication.
4. Redirect unauthenticated browser requests to Microsoft.
5. Restrict the issuer to the expected tenant (`82a0b114-bdee-4ad4-a08e-01e6c4a7f6dd` / `example.COM`).
6. Configure the app so untrusted traffic cannot bypass the App Service authentication layer.

Application settings:

```text
FLUX_AUTH_MODE=entra
FLUX_ENTRA_TENANT_ID=<tenant-guid>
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

### System-assigned (Flux runtime `b201…`)

The running App Service `FluxFinOps` already has a system-assigned identity — `az webapp identity show --name FluxFinOps -g prod-example-westus3-rg` returns `principalId 0b0fe63c… / clientId b201a36f…`. No `FLUX_MANAGED_IDENTITY_CLIENT_ID` needed — leave it unset so `ManagedIdentityCredential` picks the system MI.

Verify: `az role assignment list --assignee b201a36f-03cc-4401-aaaa-f7e463d03c60 --all` should show the 6 roles above.

### User-assigned (ADO deployer `0a84…`)

Only for deployment — not for runtime. `id-flux-cicd` (`0a843f62…`) stays assigned to the site for ADO's `flux-prod-wif` Workload Identity Federation (`azure-devops-fluxfinops` + `git-flux-main`). Not referenced by `FLUX_MANAGED_IDENTITY_CLIENT_ID`.

If you ever add a second runtime UAMI, set:

```text
FLUX_MANAGED_IDENTITY_CLIENT_ID=<user-assigned-client-id>
```

This explicitly selects which user-assigned identity the app uses when multiple are assigned. For today's single system MI, don't set it.

## 4. Grant Azure Resource Graph access

The **runtime** `b201…` already has `FinOps Platform Reader` on management group `82a0b114…` (covers `Microsoft.ResourceGraph/resources/read` tenant-wide) + `Log Analytics Reader` on `prod-monitoring-westus3-law`. No per-subscription `Reader` needed — the MG grant inherits to all Enabled subs under `example-mg` etc.

If you need to add a new subscription outside the MG, grant:

```powershell
az role assignment create `
  --assignee-object-id 0b0fe63c-4e58-4ea9-a3d3-ca89058b2c50 `
  --assignee-principal-type ServicePrincipal `
  --role Reader `
  --scope /subscriptions/<subscription-guid>
```

For a new MG, assign `FinOps Platform Reader` there instead of per sub. The custom role includes:

```text
Microsoft.CostManagement/*/read
Microsoft.ResourceGraph/resources/read
```

Flux also uses scoped grants: `Reader` + `Storage Blob Data Reader` on `stfluxexample`, `Key Vault Secrets User` on `kv-flux-prod`, `Storage Blob Data Contributor` on `fluxfinopsbackup`. Keep this read-only — Flux does not create budgets, exports, reservations, or Azure resources.

RBAC assignments can take several minutes to propagate.

## 4a. Microsoft Graph application permissions (an optional feature)

runtime managed identity (`b201…`, service principal object id `0b0fe63c…`) with a token for
`https://graph.microsoft.com/.default`. These are app role assignments on the Microsoft Graph service principal, not
Azure RBAC, so `az role assignment list` does not show them.

| Application permission | Used for |
|---|---|
| `User.Read.All` | `GET /v1.0/users`: identity, licence and report fields |
| `AuditLog.Read.All` | `signInActivity.lastSignInDateTime`, the last interactive sign-in |
| `Organization.Read.All` | `GET /v1.0/subscribedSkus`: SKU part numbers and units |

Granted 2026-09-12 00:05 UTC. To verify:

```powershell
az rest --method GET `
  --url "https://graph.microsoft.com/v1.0/servicePrincipals/0b0fe63c-4e58-4ea9-a3d3-ca89058b2c50/appRoleAssignments" `
  --query "value[].{role:appRoleId, resource:resourceDisplayName, created:createdDateTime}"
```

Expect three assignments on `Microsoft Graph`. `appRoleId` is a GUID; list the names with
`az ad sp show --id 00000003-0000-0000-c000-000000000000 --query "appRoles[].{id:id, value:value}"`. Managed identity
tokens are cached, so a new grant can take several hours to reach the job.

## 5. Select the provider

In **Integrations**:

1. add the tenant and subscription scopes;
2. select **App Service managed identity** (`b201…` system MI — no client ID prompt);
3. save;
4. synchronize.

Flux obtains a token for:

```text
https://management.azure.com/.default
```

via `ManagedIdentityCredential` (IMDS) from the runtime `b201…` MI. It then submits paginated Resource Graph requests for resources and active Advisor recommendations, followed by subscription-scoped Cost Management Query requests for actual and amortized month-to-date cost. No client secret or user access token is stored.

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
| `401` from Flux | Entra mode is enabled but App Service did not inject a principal (check auth app `e0d7…` / `2025b520…` is assigned to the site). |
| `403` with role message | User is authenticated but has no mapped Flux role (`Flux.Reader`/`Flux.Admin` on `e0d7…` not assigned to user/group). |
| Tenant mismatch | `FLUX_ENTRA_TENANT_ID` does not match the principal tenant claim (`82a0b114…`). |
| Managed identity token failure | `b201…` system MI not enabled, or `FLUX_MANAGED_IDENTITY_CLIENT_ID` set to wrong UAMI. Clear it for system MI. |
| ARG `403` | `b201…` lacks `FinOps Platform Reader` / `Reader` at MG/sub/scope. |
| Empty ARG result | `b201…` can authenticate but scope excludes configured subscriptions (check `example-mg` inheritance or orphan scope). |
| Cost `403` | `b201…` lacks `Microsoft.CostManagement/*/read` (the custom `FinOps Platform Reader`). Check MG grant. |
| Cost `429` | Cost Management throttled the query; Flux retries, preserves completed scopes, and retains previous successful scopes. |
| Graph `403` `Authorization_RequestDenied` | `b201…` lacks the Graph application permission for that call (section 4a), or the grant is newer than its cached token. |
| Graph `403` on `signInActivity` only | `AuditLog.Read.All` is missing; reading sign-in activity also needs a Microsoft Entra ID P1 or P2 tenant. |
| `95a3…` exports | SP deleted — expected. 13 Focus exports (`focus-daily` + 12 backfills) continue on schedule without it. |

## Deployment and observability

- **Deployers (historical, 2026-08-14; see the identity table above for today):** Gitea `flux-git-deployer` (`047ed09e…`, secret `git-20260814` → `AZURE_CLIENT_SECRET` in `owner/flux`, `Website Contributor` on `FluxFinOps` only, expires `2027-08-14`) is active; ADO `id-flux-cicd` (`0a843f62…`, federated `azure-devops-fluxfinops` → `flux-prod-wif`) is reserved — no free minutes, build still stamps `version.json` on Gitea. Secret was staged via ephemeral `~/.deleteme` in Cloud Shell → dev host → Gitea API, then `shred`'d (`chmod 600`, `~/flux-sp-tmp/` remains in Cloud Shell — `rm` there).
- **Deploy stamping is the build source of truth.** `.gitea/workflows/deploy.yml` step "Stamp build version" writes `version.json` (`frontend/dist/version.json` + `version.json`) from `GITHUB_SHA` (before 2026-09-11, `azure-pipelines.yml` from `$(Build.SourceVersion)`); `settings.build_commit` hydrates from it. The additive `az webapp config appsettings set` step reapplies safety-net keys (`FLUX_HOST=0.0.0.0`, `FLUX_PORT=8000`, `WEBSITE_SKIP_RUNNING_KUDUAGENT=false`, `FLUX_AUTH_MODE=entra`) so a destructive `GET .../config/appsettings`-then-`PUT` wipe (2026-08-08 incident: `GET` returns `{}` even when 29+ keys exist — use `POST .../config/appsettings/list`) self-heals on next deploy.
- **What is deployed:** The `FluxFinOps` App Service runs `python app.py` on `0.0.0.0:8000` (`WEBSITE_RUN_FROM_PACKAGE=1`, `PYTHONPATH` vendored), with `FLUX_SYNC_WORKER_MODE=embedded` (the sync worker runs as a thread in the web process; the continuous `flux-sync-worker` WebJob is no longer used). Dev host dev is `8765` on `192.0.2.10` (`flux.example.com` inside Contoso VPN); optional Rill is `8786`. Dev host dev DB `data/flux.duckdb` ~22 MB; prod snapshot ~9.4 GB (single-writer `writer.lock`/WAL — `CHECKPOINT` before `cp`). Dev host `flux.service` (systemd on `185`) is optional dev-only.
- **Verify the build:** `curl https://flux.example.com/api/health` → `commit: 8d600c4` (for `2.0.0`, prior `840e20f` · `ca66a85`); `curl -H "X-MS-CLIENT-PRINCIPAL: ..." https://flux.example.com/api/session` → `build` + `dataCurrency`; UI Shell header chip (click-to-copy) + footer `v2.0.0 · 8d600c4`.
