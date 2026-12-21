# Ensures a FOCUS v1.0 daily cost export exists for every Flux-configured
# subscription. Idempotent: skips subscriptions that already have an export
# named $exportName, so this is safe to run monthly as a catch-all for newly
# onboarded subscriptions without disturbing existing schedules.
#
# Format/container/prefix/version below are exact requirements of
# api/database.py's FOCUS importer (read_csv, all_varchar; container
# "cost-management"; prefix "focus/") -- do not change without also
# updating FLUX_FOCUS_STORAGE_CONTAINER / FLUX_FOCUS_STORAGE_PREFIX.

$storageSubscriptionId = "1c8d9c2e-f52c-4659-ac31-fbc3d74959d2"  # prod-platops-sub
$resourceGroup          = "prod-example-westus3-rg"
$storageAccount         = "stfluxexample"
$container              = "cost-management"
$exportName             = "focus-daily"

# label -> subscription id, for every Flux-configured subscription that can
# carry a FOCUS export. Extended 2026-08-02 when the estate grew to all 22
# tenant subscriptions, and on 2026-09-11 to the 24 of 26 enabled ones: four
# newer subscriptions, plus four whose exports were created by hand under the
# name "focus-daily-<label>" (prod-eu-iaas-sub, prod-uk-iaas-sub, dev-sub,
# prod-sub). The EaC billing grants (policy/rbac/flux-billing-exports/
# subscriptions.json) must list the same subscriptions. Deliberately absent:
#   - corp-test-sub (3cbaf814-5c34-47d0-ae80-3bb3c9feb827): Azure froze it
#     for inactivity; a deny assignment blocks every write until Microsoft
#     support unfreezes it.
#   - visual-studio-professional (72623152-7775-4817-acda-6712678c779f):
#     WebDirect agreement type; Azure rejects FocusCost exports for it
#     outright ("not supported for Agreement Type: WebDirect", run 414).
#     Its cost still arrives through the Query API collector.
$subscriptions = [ordered]@{
    "dev-eu-iaas-sub"             = "dd5b425f-e625-4120-aaf2-345ca95d9baa"
    "prod-connectivity-sub"      = "97ed6594-4e80-40a1-a470-5fc094cdbc8f"
    "dev-uk-iaas-sub"             = "de1d5d34-337c-4864-afab-02e01f5f08c3"
    "prod-uk-iaas-sub-ot"         = "a577636a-af85-4120-aea5-c5a789d7beae"
    "shared-services-sub"        = "1b4b778e-6f8d-477d-aa82-1fe0f1783932"
    "prod-platops-sub"           = "1c8d9c2e-f52c-4659-ac31-fbc3d74959d2"
    "prod-uk-avd-sub"             = "9c6b6f9d-3ee5-4c5c-ae25-a17027f58b7c"
    "corp-prod-sub"               = "84dcb38d-6eef-4abd-a8e4-6c33727073a5"
    "corp-dev-sub"                = "9c135020-9361-485c-a1de-e284d300c654"
    "azure-subscription-1"       = "bf0082b8-bfb1-44b9-afbd-b0c31f4b416c"
    "apps-fabric-prod-sub"    = "800dd262-52a6-40f5-a1b8-7502782abd05"
    "apps-ado-prod-sub"       = "31bb403b-b027-4be4-ae1f-1b676a893ad6"
    "apps-adf-prod-sub"       = "4ccdf776-52a8-462c-a93c-cbc40c0f6a02"
    "corp-sandbox-sub"            = "8a8c3b55-9e96-4df0-ab3a-9de7054c1ecf"
    "apps-fabric-dev-sub"     = "6cc22c4c-7fef-49e5-a6bb-34a63a2daf1c"
    "dev-team-sub"                = "f1083f38-e0ab-4c32-a442-b7fa00a5b5e0"
    "prod-eu-iaas-sub"            = "4e47ddf0-f7be-4121-a929-5a8d36e878be"
    "prod-uk-iaas-sub"            = "1a46d78a-4891-4e05-a99e-1edf6c49cd85"
    "dev-sub"                    = "1931954b-1cd6-4470-ac03-f5fc5c900c70"
    "prod-sub"                   = "d338c41c-e62b-4742-a3fc-134b099c68a3"
    "dev-platops-sub"            = "20bd8490-3b99-46c3-ae7c-3204664cd647"
    "dev-ai-poc-sub"              = "e31fd50d-54e3-434e-a2e2-4f012ec0fe22"
    "prod-team-sub"               = "a73db62c-42a6-4872-a4b0-c334a52f71fb"
    "test-team-sub"               = "af3744c7-4e6f-4c37-a78f-30bfa0fbc8c7"
}

az account set --subscription $storageSubscriptionId

$storageId = "/subscriptions/$storageSubscriptionId/resourceGroups/$resourceGroup/providers/Microsoft.Storage/storageAccounts/$storageAccount"

az storage container create `
    --name $container `
    --account-name $storageAccount `
    --auth-mode login | Out-Null

$location = az storage account show --ids $storageId --query primaryLocation --output tsv

$startDate = (Get-Date).ToUniversalTime().AddMinutes(10).ToString("yyyy-MM-ddTHH:mm:ssZ")
$endDate   = (Get-Date).ToUniversalTime().AddYears(10).ToString("yyyy-MM-ddTHH:mm:ssZ")

$failures = @()

foreach ($label in $subscriptions.Keys) {
    $subscriptionId = $subscriptions[$label]
    $scope = "/subscriptions/$subscriptionId"

    # Microsoft.CostManagementExports is a distinct RP namespace from
    # Microsoft.CostManagement (used for reading cost data) and is
    # registered per subscription, not tenant-wide. "Cost Management
    # Contributor" does not include register/action, so this identity can
    # only ever read registration state, not perform a fresh registration --
    # confirmed live 2026-07-30, when register calls failed with
    # AuthorizationFailed on all 7 subscriptions despite the role grant.
    # Reading state needs no extra permission, so check first and only
    # attempt (and fail loudly on) a register call when actually needed --
    # that keeps already-registered subscriptions working every month even
    # though this identity can't register a genuinely new one itself.
    $state = az provider show --namespace Microsoft.CostManagementExports --subscription $subscriptionId --query registrationState -o tsv 2>$null
    if ($state -ne "Registered") {
        try {
            az provider register --namespace Microsoft.CostManagementExports --subscription $subscriptionId --wait 2>&1 | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "provider register exited $LASTEXITCODE" }
        } catch {
            Write-Host "FAIL  $label ($subscriptionId): Microsoft.CostManagementExports is '$state', not Registered, and this identity cannot register it ($_). Register it manually (az provider register --namespace Microsoft.CostManagementExports --subscription $subscriptionId), then re-run."
            $failures += $label
            continue
        }
    }

    $uri = "https://management.azure.com$scope/providers/Microsoft.CostManagement/exports/$exportName`?api-version=2025-03-01"

    # An export created by hand before the subscription joined this map is named
    # "focus-daily-<label>" and writes to the same folder. Treat either name as
    # present, so the script never adds a second export delivering the same data.
    $present = $null
    foreach ($candidate in @($exportName, "$exportName-$label")) {
        $existing = az rest --method get --uri "https://management.azure.com$scope/providers/Microsoft.CostManagement/exports/$candidate`?api-version=2025-03-01" 2>$null
        if ($LASTEXITCODE -eq 0 -and $existing) { $present = $candidate; break }
    }
    if ($present) {
        Write-Host "SKIP  $label ($subscriptionId): export $present already exists"
        continue
    }

    # No "identity" block: that requests Cost Management's newer
    # identity-based delivery mode, which provisions a new system-assigned
    # managed identity on the export resource -- a directory-level operation
    # requiring more than ARM RBAC. Flux-FinOps-Export-Provisioner
    # deliberately holds only ARM roles (no directory role), so that mode
    # failed with an opaque RBACAccessDenied regardless of its correctly
    # scoped Cost Management Contributor grant (confirmed live 2026-07-30).
    # The classic mode below relies on Cost Management's own first-party
    # service principal for delivery, authorized purely via the caller's
    # Storage Blob Data Contributor grant on the destination.
    $payload = @{
        location = $location
        properties = @{
            format                = "Csv"
            dataOverwriteBehavior = "OverwritePreviousReport"
            partitionData         = $true
            exportDescription     = "FluxFinOps daily FOCUS cost export for $label"
            definition = @{
                type      = "FocusCost"
                timeframe = "MonthToDate"
                dataSet   = @{
                    granularity   = "Daily"
                    configuration = @{ dataVersion = "1.0" }
                }
            }
            deliveryInfo = @{
                destination = @{
                    type           = "AzureBlob"
                    resourceId     = $storageId
                    container      = $container
                    rootFolderPath = "focus/$label"
                }
            }
            schedule = @{
                status     = "Active"
                recurrence = "Daily"
                recurrencePeriod = @{ from = $startDate; to = $endDate }
            }
        }
    } | ConvertTo-Json -Depth 20

    Write-Host "CREATE $label ($subscriptionId)"
    az rest --method PUT --uri $uri --body $payload | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "FAIL  $label ($subscriptionId): export creation failed"
        $failures += $label
    }
}

if ($failures.Count -gt 0) {
    Write-Host ""
    Write-Host "Completed with $($failures.Count) failure(s): $($failures -join ', ')"
    exit 1
}
