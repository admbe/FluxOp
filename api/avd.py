"""Azure Virtual Desktop monitoring: queries, parsing and rules (docs/AVD-MONITORING.md).

Pure functions only; ``avd_job`` runs them and ``avd_store`` persists them.

Two sources, both read with the app's managed identity:

* **Resource Graph** for the AVD estate: host pools, session hosts, application
  groups, workspaces and scaling plans. One ARM ``GET`` per host pool, scaling
  plan, workspace and application group reads its diagnostic settings, which is
  how the Log Analytics workspaces are discovered (no workspace setting to keep
  in sync) and how missing diagnostics are reported.
* **Log Analytics** (the ``WVD*`` tables the diagnostic settings write, plus
  ``Perf`` when the AVD Insights data collection rule is deployed). Each stream
  is collected in checkpointed windows and aggregated in KQL so Flux stores one
  row per connection, per host-hour or per event rather than raw telemetry.

Connection rows are keyed by the connection's ``Started`` event. A connection
that starts near the end of a window can still move to ``Connected`` or
``Completed`` hours later, so every run re-collects the trailing
``connection_recompute_hours`` and replaces those rows (see ``plan_windows``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

SOURCE = "avd"
LEASE = "avd"
METHOD_VERSION = "avd_v1"

STREAM_CONNECTIONS = "connections"
STREAM_ERRORS = "errors"
STREAM_HOST_HEALTH = "host_health"
STREAM_AUTOSCALE = "autoscale"
STREAM_HOST_PERF = "host_perf"
LOG_STREAMS = (
    STREAM_CONNECTIONS,
    STREAM_ERRORS,
    STREAM_HOST_HEALTH,
    STREAM_AUTOSCALE,
    STREAM_HOST_PERF,
)

KIND_HOST_POOL = "host_pool"
KIND_SESSION_HOST = "session_host"
KIND_APP_GROUP = "app_group"
KIND_WORKSPACE = "workspace"
KIND_SCALING_PLAN = "scaling_plan"
KIND_DIAGNOSTICS = "diagnostics"
KIND_LOG_WORKSPACE = "log_workspace"
INVENTORY_KINDS = (
    KIND_HOST_POOL,
    KIND_SESSION_HOST,
    KIND_APP_GROUP,
    KIND_WORKSPACE,
    KIND_SCALING_PLAN,
    KIND_DIAGNOSTICS,
    KIND_LOG_WORKSPACE,
)

DIAGNOSTIC_SETTINGS_API_VERSION = "2021-05-01-preview"

# Diagnostic categories a host pool needs for the Flux views. "allLogs" (a
# category group) covers all of them. Autoscale evaluations
# (WVDAutoscaleEvaluationPooled) are a host pool category too; the scaling
# plan's own "Autoscale" category feeds a different table. It is only
# required on a pooled host pool with a scaling plan (see
# avd_job.collect_inventory).
HOST_POOL_CATEGORIES = {
    "Connection": "connections, reliability and users",
    "Error": "connection errors",
    "Checkpoint": "sign-in and connection timings",
    "AgentHealthStatus": "session host health",
    "NetworkData": "round-trip time and bandwidth",
    "AutoscaleEvaluationPooled": "scaling plan evaluations",
}
AUTOSCALE_CATEGORY = "AutoscaleEvaluationPooled"
REQUIRED_CATEGORIES = {
    KIND_HOST_POOL: HOST_POOL_CATEGORIES,
}

# Session host health checks, by the numeric HealthCheckName the agent
# reports. Labels confirmed from the checks' own messages in production
# (2026-09-18); an unknown number is shown as "Check N".
HEALTH_CHECK_LABELS = {
    "0": "Domain joined",
    "1": "Domain trust",
    "2": "FSLogix",
    "3": "SxS stack listener",
    "4": "Required URLs reachable",
    "5": "Monitoring agent",
    "6": "Domain reachable",
    "7": "WebRTC redirector",
    "8": "Supported encryption",
    "9": "Metadata service (IMDS)",
    "10": "App attach (MSIX) staged",
    "11": "TURN relay (UDP)",
    "19": "Microsoft Entra ID join",
}

# Connection outcomes derived from the WVDConnections states.
OUTCOME_SUCCEEDED = "succeeded"
OUTCOME_FAILED = "failed"
OUTCOME_IN_PROGRESS = "in_progress"
# A connection with no Connected state that is younger than this is still
# being set up, not failed.
IN_PROGRESS_GRACE = timedelta(minutes=30)


# ---------------------------------------------------------------- utilities


def utc(value: Any) -> datetime | None:
    """Parse a KQL/ARM timestamp (seven fractional digits allowed) as UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        text = re.sub(r"(\.\d{6})\d+", r"\1", str(value).strip())
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def iso(value: Any) -> str | None:
    moment = utc(value)
    return moment.isoformat().replace("+00:00", "Z") if moment else None


def number(value: Any) -> float | None:
    """A float from KQL/ARM output; '14,235' (FSLogix) parses as 14235."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
    else:
        try:
            result = float(str(value).replace(",", "").strip())
        except ValueError:
            return None
    return None if result != result else result  # NaN


def integer(value: Any) -> int | None:
    result = number(value)
    return int(result) if result is not None else None


def text(value: Any, limit: int = 0) -> str:
    result = "" if value is None else str(value).strip()
    return result[:limit] if limit else result


def lower_id(value: Any) -> str:
    return text(value).lower().rstrip("/")


def truthy(value: Any) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    lowered = str(value).strip().lower()
    if lowered in {"true", "1", "yes"}:
        return True
    if lowered in {"false", "0", "no"}:
        return False
    return None


def host_pool_of(resource_id: Any) -> str:
    """The host pool ARM id for a host pool or session host id, else ''."""
    value = lower_id(resource_id)
    marker = "/providers/microsoft.desktopvirtualization/hostpools/"
    index = value.find(marker)
    if index < 0:
        return ""
    rest = value[index + len(marker):]
    return value[: index + len(marker)] + rest.split("/", 1)[0]


def resource_name(resource_id: Any) -> str:
    return lower_id(resource_id).rsplit("/", 1)[-1]


def short_host_name(value: Any) -> str:
    """Session host names arrive as FQDNs in logs and as short names in ARG."""
    return text(value).lower().split(".", 1)[0]


def _kql_time(moment: datetime) -> str:
    return utc(moment).strftime("%Y-%m-%dT%H:%M:%SZ")


def _kql_string(value: str) -> str:
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


# ---------------------------------------------------------------- windows


def floor_hour(moment: datetime) -> datetime:
    moment = utc(moment)
    return moment.replace(minute=0, second=0, microsecond=0)


def plan_windows(
    checkpoint: datetime | None,
    now: datetime,
    *,
    backfill_days: int,
    overlap_hours: int,
    chunk_hours: int,
) -> list[tuple[datetime, datetime]]:
    """Hour-aligned collection windows for one stream and workspace.

    First run: the backfill. Later runs: from ``checkpoint - overlap_hours``
    (re-collecting rows that can still change) to the current hour. Never
    earlier than the backfill horizon, always chunked so one query stays well
    inside the API's 500k-row / 64 MB response limit.
    """
    end = floor_hour(now)
    horizon = end - timedelta(days=max(1, backfill_days))
    if checkpoint is None:
        start = horizon
    else:
        start = max(horizon, floor_hour(checkpoint) - timedelta(hours=max(0, overlap_hours)))
    windows: list[tuple[datetime, datetime]] = []
    cursor = start
    step = timedelta(hours=max(1, chunk_hours))
    while cursor < end:
        chunk_end = min(end, cursor + step)
        windows.append((cursor, chunk_end))
        cursor = chunk_end
    return windows


# ---------------------------------------------------------------- Resource Graph

HOST_POOLS_QUERY = r"""
Resources
| where type =~ 'microsoft.desktopvirtualization/hostpools'
| project id = tolower(id), name, subscriptionId = tolower(subscriptionId), resourceGroup,
    location, tags,
    hostPoolType = tostring(properties.hostPoolType),
    loadBalancerType = tostring(properties.loadBalancerType),
    maxSessionLimit = toint(properties.maxSessionLimit),
    validationEnvironment = tobool(properties.validationEnvironment),
    startVMOnConnect = tobool(properties.startVMOnConnect),
    preferredAppGroupType = tostring(properties.preferredAppGroupType),
    personalDesktopAssignmentType = tostring(properties.personalDesktopAssignmentType),
    friendlyName = tostring(properties.friendlyName),
    applicationGroupReferences = properties.applicationGroupReferences
| order by id asc
""".strip()

SESSION_HOSTS_QUERY = r"""
DesktopVirtualizationResources
| where type =~ 'microsoft.desktopvirtualization/hostpools/sessionhosts'
| project id = tolower(id), name, subscriptionId = tolower(subscriptionId), resourceGroup,
    status = tostring(properties.status),
    allowNewSession = tobool(properties.allowNewSession),
    sessions = toint(properties.sessions),
    assignedUser = tostring(properties.assignedUser),
    agentVersion = tostring(properties.agentVersion),
    osVersion = tostring(properties.osVersion),
    sxSStackVersion = tostring(properties.sxSStackVersion),
    updateState = tostring(properties.updateState),
    updateErrorMessage = tostring(properties.updateErrorMessage),
    lastHeartBeat = tostring(properties.lastHeartBeat),
    statusTimestamp = tostring(properties.statusTimestamp),
    lastUpdateTime = tostring(properties.lastUpdateTime),
    vmResourceId = tolower(tostring(properties.resourceId)),
    healthChecks = properties.sessionHostHealthCheckResults
| order by id asc
""".strip()

APP_GROUPS_QUERY = r"""
Resources
| where type =~ 'microsoft.desktopvirtualization/applicationgroups'
| project id = tolower(id), name, subscriptionId = tolower(subscriptionId), resourceGroup, location,
    applicationGroupType = tostring(properties.applicationGroupType),
    hostPoolId = tolower(tostring(properties.hostPoolArmPath)),
    workspaceId = tolower(tostring(properties.workspaceArmPath)),
    friendlyName = tostring(properties.friendlyName)
| order by id asc
""".strip()

WORKSPACES_QUERY = r"""
Resources
| where type =~ 'microsoft.desktopvirtualization/workspaces'
| project id = tolower(id), name, subscriptionId = tolower(subscriptionId), resourceGroup, location,
    friendlyName = tostring(properties.friendlyName),
    publicNetworkAccess = tostring(properties.publicNetworkAccess),
    applicationGroupReferences = properties.applicationGroupReferences
| order by id asc
""".strip()

SCALING_PLANS_QUERY = r"""
Resources
| where type =~ 'microsoft.desktopvirtualization/scalingplans'
| project id = tolower(id), name, subscriptionId = tolower(subscriptionId), resourceGroup, location,
    hostPoolType = tostring(properties.hostPoolType),
    timeZone = tostring(properties.timeZone),
    exclusionTag = tostring(properties.exclusionTag),
    hostPoolReferences = properties.hostPoolReferences,
    schedules = properties.schedules
| order by id asc
""".strip()


def log_workspaces_query(workspace_ids: Iterable[str]) -> str:
    ids = sorted({lower_id(item) for item in workspace_ids if lower_id(item)})
    listed = ", ".join(_kql_string(item) for item in ids) or "''"
    return (
        "Resources\n"
        "| where type =~ 'microsoft.operationalinsights/workspaces'\n"
        f"| where tolower(id) in ({listed})\n"
        "| project id = tolower(id), name, subscriptionId = tolower(subscriptionId), "
        "resourceGroup, location, customerId = tostring(properties.customerId), "
        "retentionInDays = toint(properties.retentionInDays)"
    )


def perf_workspaces_query(customer_ids: Iterable[str]) -> str:
    """Workspaces by customer id (GUID): the performance-counter sources."""
    ids = sorted({str(item or "").strip().lower() for item in customer_ids if str(item or "").strip()})
    listed = ", ".join(_kql_string(item) for item in ids) or "''"
    return (
        "Resources\n"
        "| where type =~ 'microsoft.operationalinsights/workspaces'\n"
        f"| where tolower(tostring(properties.customerId)) in ({listed})\n"
        "| project id = tolower(id), name, subscriptionId = tolower(subscriptionId), "
        "resourceGroup, location, customerId = tostring(properties.customerId), "
        "retentionInDays = toint(properties.retentionInDays)"
    )


def _references(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return [lower_id(value)] if value else []
    if isinstance(value, list):
        return sorted({lower_id(item) for item in value if lower_id(item)})
    return []


def _json(value: Any) -> Any:
    if isinstance(value, str) and value[:1] in "[{":
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def normalize_host_pool(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "resourceId": lower_id(row.get("id")),
        "name": text(row.get("name")),
        "subscriptionId": lower_id(row.get("subscriptionId")),
        "resourceGroup": text(row.get("resourceGroup")),
        "location": text(row.get("location")).lower(),
        "hostPoolType": text(row.get("hostPoolType")),
        "loadBalancerType": text(row.get("loadBalancerType")),
        "maxSessionLimit": integer(row.get("maxSessionLimit")),
        "validationEnvironment": bool(truthy(row.get("validationEnvironment"))),
        "startVmOnConnect": bool(truthy(row.get("startVMOnConnect"))),
        "preferredAppGroupType": text(row.get("preferredAppGroupType")),
        "personalDesktopAssignmentType": text(row.get("personalDesktopAssignmentType")),
        "friendlyName": text(row.get("friendlyName")),
        "applicationGroupIds": _references(row.get("applicationGroupReferences")),
        "tags": _json(row.get("tags")) or {},
    }


def normalize_health_checks(value: Any) -> list[dict[str, Any]]:
    """Session host health checks as [{check, label, healthy, message}]."""
    items = _json(value)
    if not isinstance(items, list):
        return []
    checks = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        name = text(item.get("healthCheckName", item.get("HealthCheckName")))
        result = text(item.get("healthCheckResult", item.get("HealthCheckResult")))
        details = item.get("additionalFailureDetails") or item.get("AdditionalFailureDetails") or {}
        message = text(details.get("message") or details.get("Message"), 300) if isinstance(details, Mapping) else ""
        healthy = result in {"1", "HealthCheckSucceeded"}
        checks.append(
            {
                "check": name,
                "label": HEALTH_CHECK_LABELS.get(name, name if not name.isdigit() else f"Check {name}"),
                "healthy": healthy,
                "result": result,
                "message": message,
            }
        )
    return checks


def normalize_session_host(row: Mapping[str, Any]) -> dict[str, Any]:
    resource_id = lower_id(row.get("id"))
    raw_name = text(row.get("name"))
    host_name = raw_name.split("/", 1)[-1]
    checks = normalize_health_checks(row.get("healthChecks"))
    return {
        "resourceId": resource_id,
        "hostPoolId": host_pool_of(resource_id),
        "name": host_name,
        "shortName": short_host_name(host_name),
        "subscriptionId": lower_id(row.get("subscriptionId")),
        "resourceGroup": text(row.get("resourceGroup")),
        "vmResourceId": lower_id(row.get("vmResourceId")),
        "status": text(row.get("status")),
        "allowNewSession": truthy(row.get("allowNewSession")),
        "sessions": integer(row.get("sessions")) or 0,
        "assignedUser": text(row.get("assignedUser")),
        "agentVersion": text(row.get("agentVersion")),
        "osVersion": text(row.get("osVersion")),
        "sxsStackVersion": text(row.get("sxSStackVersion")),
        "updateState": text(row.get("updateState")),
        "updateErrorMessage": text(row.get("updateErrorMessage"), 300),
        "lastHeartBeat": iso(row.get("lastHeartBeat")),
        "statusTimestamp": iso(row.get("statusTimestamp")),
        "lastUpdateTime": iso(row.get("lastUpdateTime")),
        "healthChecks": checks,
        "failedHealthChecks": [item["label"] for item in checks if not item["healthy"]],
    }


def normalize_app_group(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "resourceId": lower_id(row.get("id")),
        "name": text(row.get("name")),
        "subscriptionId": lower_id(row.get("subscriptionId")),
        "resourceGroup": text(row.get("resourceGroup")),
        "location": text(row.get("location")).lower(),
        "applicationGroupType": text(row.get("applicationGroupType")),
        "hostPoolId": lower_id(row.get("hostPoolId")),
        "workspaceId": lower_id(row.get("workspaceId")),
        "friendlyName": text(row.get("friendlyName")),
    }


def normalize_workspace(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "resourceId": lower_id(row.get("id")),
        "name": text(row.get("name")),
        "subscriptionId": lower_id(row.get("subscriptionId")),
        "resourceGroup": text(row.get("resourceGroup")),
        "location": text(row.get("location")).lower(),
        "friendlyName": text(row.get("friendlyName")),
        "publicNetworkAccess": text(row.get("publicNetworkAccess")),
        "applicationGroupIds": _references(row.get("applicationGroupReferences")),
    }


def normalize_scaling_plan(row: Mapping[str, Any]) -> dict[str, Any]:
    references = _json(row.get("hostPoolReferences"))
    pools = []
    if isinstance(references, list):
        for item in references:
            if isinstance(item, Mapping):
                pools.append(
                    {
                        "hostPoolId": lower_id(item.get("hostPoolArmPath")),
                        "enabled": bool(truthy(item.get("scalingPlanEnabled"))),
                    }
                )
    schedules = _json(row.get("schedules"))
    return {
        "resourceId": lower_id(row.get("id")),
        "name": text(row.get("name")),
        "subscriptionId": lower_id(row.get("subscriptionId")),
        "resourceGroup": text(row.get("resourceGroup")),
        "location": text(row.get("location")).lower(),
        "hostPoolType": text(row.get("hostPoolType")),
        "timeZone": text(row.get("timeZone")),
        "exclusionTag": text(row.get("exclusionTag")),
        "hostPools": pools,
        "schedules": schedules if isinstance(schedules, list) else [],
    }


def normalize_log_workspace(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "resourceId": lower_id(row.get("id")),
        "name": text(row.get("name")),
        "subscriptionId": lower_id(row.get("subscriptionId")),
        "resourceGroup": text(row.get("resourceGroup")),
        "location": text(row.get("location")).lower(),
        "customerId": text(row.get("customerId")).lower(),
        "retentionInDays": integer(row.get("retentionInDays")),
    }


def parse_diagnostic_settings(resource_id: str, kind: str, items: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """One AVD resource's diagnostic settings: destination workspaces and the
    log categories they carry. ``allLogs`` (a category group) covers every
    category, so a host pool on allLogs is never reported as missing one."""
    workspaces: set[str] = set()
    categories: set[str] = set()
    settings = []
    for item in items:
        properties = item.get("properties") if isinstance(item.get("properties"), Mapping) else {}
        workspace = lower_id(properties.get("workspaceId"))
        enabled = []
        for log in properties.get("logs") or []:
            if not isinstance(log, Mapping) or not truthy(log.get("enabled")):
                continue
            name = text(log.get("category") or log.get("categoryGroup"))
            if name:
                enabled.append(name)
        if workspace:
            workspaces.add(workspace)
            categories.update(enabled)
        settings.append({"name": text(item.get("name")), "workspaceId": workspace, "categories": sorted(enabled)})
    all_logs = bool({"allLogs", "AllLogs", "alllogs"} & categories)
    required = REQUIRED_CATEGORIES.get(kind, {})
    missing = [] if all_logs else [name for name in required if name not in categories]
    return {
        "resourceId": lower_id(resource_id),
        "resourceKind": kind,
        "hasDiagnostics": bool(workspaces),
        "workspaceIds": sorted(workspaces),
        "categories": sorted(categories),
        "allLogs": all_logs,
        "missingCategories": missing,
        "settings": settings,
    }


# ---------------------------------------------------------------- KQL

CONNECTION_COLUMNS = (
    "CorrelationId", "StartedAt", "ConnectedAt", "CompletedAt", "LastSeen", "UserName",
    "SessionHostName", "SessionHostVmId", "SessionHostPoolType", "ClientOS", "ClientType",
    "ClientVersion", "TransportType", "GatewayRegion", "ConnectionType", "ResourceAlias",
    "ResourceId", "ErrorCount", "FirstErrorSymbolic", "FirstErrorService", "RttP50", "RttP95",
    "BandwidthP50", "NetworkSamples", "LogonMs", "GroupPolicyMs", "NewSession", "ShellReadyMs",
    "ProfileLoadMs", "CredentialPromptMs", "FirstFrameAt", "UdpType", "DisconnectSymbolic",
)


def connections_query(start: datetime, end: datetime, lookahead_hours: int) -> str:
    """One row per connection whose Started event falls in [start, end).

    Later states, errors, network samples and checkpoints are read up to
    ``lookahead_hours`` past the window so a long session still resolves.
    """
    horizon = utc(end) + timedelta(hours=max(1, lookahead_hours))
    s, e, h = _kql_time(start), _kql_time(end), _kql_time(horizon)
    return f"""
let startTime = datetime({s});
let endTime = datetime({e});
let horizon = datetime({h});
let ids = WVDConnections
    | where TimeGenerated >= startTime and TimeGenerated < endTime and State == "Started"
    | distinct CorrelationId;
let conn = WVDConnections
    | where TimeGenerated >= startTime and TimeGenerated < horizon and CorrelationId in (ids)
    | summarize StartedAt = minif(TimeGenerated, State == "Started"),
        ConnectedAt = minif(TimeGenerated, State == "Connected"),
        CompletedAt = maxif(TimeGenerated, State == "Completed"),
        LastSeen = max(TimeGenerated),
        UserName = take_anyif(UserName, isnotempty(UserName)),
        SessionHostName = take_anyif(SessionHostName, isnotempty(SessionHostName)),
        SessionHostVmId = take_anyif(SessionHostAzureVmId, isnotempty(SessionHostAzureVmId)),
        SessionHostPoolType = take_anyif(SessionHostPoolType, isnotempty(SessionHostPoolType)),
        ClientOS = take_anyif(ClientOS, isnotempty(ClientOS)),
        ClientType = take_anyif(ClientType, isnotempty(ClientType)),
        ClientVersion = take_anyif(ClientVersion, isnotempty(ClientVersion)),
        ConnectedTransport = take_anyif(TransportType, State == "Connected" and isnotempty(TransportType)),
        AnyTransport = take_anyif(TransportType, isnotempty(TransportType)),
        GatewayRegion = take_anyif(GatewayRegion, isnotempty(GatewayRegion)),
        ConnectionType = take_anyif(ConnectionType, isnotempty(ConnectionType)),
        ResourceAlias = take_anyif(ResourceAlias, isnotempty(ResourceAlias)),
        ResourceId = take_any(tolower(_ResourceId))
        by CorrelationId
    | extend TransportType = iff(isnotempty(ConnectedTransport), ConnectedTransport, AnyTransport);
let errs = WVDErrors
    | where TimeGenerated >= startTime and TimeGenerated < horizon and CorrelationId in (ids)
    | summarize arg_min(TimeGenerated, CodeSymbolic, ServiceError), ErrorCount = count() by CorrelationId
    | project CorrelationId, ErrorCount, FirstErrorSymbolic = CodeSymbolic, FirstErrorService = tostring(ServiceError);
let net = WVDConnectionNetworkData
    | where TimeGenerated >= startTime and TimeGenerated < horizon and CorrelationId in (ids)
    | summarize RttP50 = percentile(EstRoundTripTimeInMs, 50), RttP95 = percentile(EstRoundTripTimeInMs, 95),
        BandwidthP50 = percentile(EstAvailableBandwidthKBps, 50), NetworkSamples = count() by CorrelationId;
let cp = WVDCheckpoints
    | where TimeGenerated >= startTime and TimeGenerated < horizon and CorrelationId in (ids)
    | where Name in ("LogonDelay", "ShellReady", "ProfileLoggedOn", "ShortpathEstablished",
        "RdpStackDisconnect", "FirstGraphicsFrame", "OnCredentialsAcquisitionCompleted")
    | extend P = todynamic(Parameters)
    // LogonDelay fires for a full sign-in (LogonType DirectSession, ~15 s)
    // and for the reconnect handshake (TemporarySession, a few ms); only the
    // first is a sign-in.
    | extend FullSignIn = Name == "LogonDelay" and tostring(P.LogonType) != "TemporarySession"
    | summarize LogonMs = maxif(todouble(tostring(P.WinLogon_Total)), FullSignIn),
        GroupPolicyMs = maxif(todouble(tostring(P.WinLogon_Logon_GPClient)), FullSignIn),
        NewSession = countif(FullSignIn) > 0,
        ShellReadyMs = maxif(todouble(tostring(P.DurationMs)), Name == "ShellReady"),
        ProfileLoadMs = maxif(todouble(replace_string(tostring(P.DurationMs), ",", "")), Name == "ProfileLoggedOn"),
        CredentialPromptMs = maxif(todouble(tostring(P.DurationMS)), Name == "OnCredentialsAcquisitionCompleted"),
        FirstFrameAt = minif(TimeGenerated, Name == "FirstGraphicsFrame"),
        UdpType = take_anyif(tostring(P.initialUdpType), Name == "ShortpathEstablished"),
        DisconnectSymbolic = take_anyif(tostring(P.codeSymbolic), Name == "RdpStackDisconnect")
        by CorrelationId;
conn
| join kind=leftouter errs on CorrelationId
| join kind=leftouter net on CorrelationId
| join kind=leftouter cp on CorrelationId
| project {", ".join(CONNECTION_COLUMNS)}
""".strip()


ERROR_COLUMNS = (
    "TimeGenerated", "CorrelationId", "UserName", "ActivityType", "Source", "Code",
    "CodeSymbolic", "Message", "ServiceError", "Operation", "ResourceId",
)


def errors_query(start: datetime, end: datetime) -> str:
    return f"""
WVDErrors
| where TimeGenerated >= datetime({_kql_time(start)}) and TimeGenerated < datetime({_kql_time(end)})
| project TimeGenerated, CorrelationId, UserName, ActivityType, Source, Code = tostring(Code),
    CodeSymbolic, Message = substring(Message, 0, 1000), ServiceError = tostring(ServiceError),
    Operation, ResourceId = tolower(_ResourceId)
""".strip()


HOST_HEALTH_COLUMNS = (
    "Hour", "ResourceId", "SessionHostName", "SessionHostResourceId", "Samples",
    "AvailableSamples", "UnavailableSamples", "ShutdownSamples", "UpgradingSamples",
    "LastStatus", "AgentVersion", "SxSStackVersion", "OSVersion", "AllowNewSessions",
    "UpgradeState", "UpgradeErrorMsg", "LastHeartBeat", "MaxActiveSessions",
    "MaxInactiveSessions", "FailedCheckSamples", "LastFailedChecks",
)


def host_health_query(start: datetime, end: datetime) -> str:
    """Hourly per-host rollup of the agent heartbeat (about one row a minute
    per running host), with the last state seen in the hour."""
    return f"""
WVDAgentHealthStatus
| where TimeGenerated >= datetime({_kql_time(start)}) and TimeGenerated < datetime({_kql_time(end)})
| extend Checks = todynamic(SessionHostHealthCheckResult)
| mv-apply C = Checks on (
    where toint(C.HealthCheckResult) != 1
    | summarize RowFailed = make_list(strcat(tostring(C.HealthCheckName), "|",
        substring(tostring(C.AdditionalFailureDetails.Message), 0, 200)))
  )
| summarize arg_max(TimeGenerated, Status, AgentVersion, SxSStackVersion, OSVersion, AllowNewSessions,
        UpgradeState, UpgradeErrorMsg, LastHeartBeat),
    Samples = count(),
    AvailableSamples = countif(Status == "Available"),
    UnavailableSamples = countif(Status == "Unavailable"),
    ShutdownSamples = countif(Status == "Shutdown"),
    UpgradingSamples = countif(Status in ("Upgrading", "UpgradeFailed")),
    MaxActiveSessions = max(toint(ActiveSessions)),
    MaxInactiveSessions = max(toint(InactiveSessions)),
    FailedCheckSamples = countif(array_length(RowFailed) > 0),
    LastFailedChecks = take_anyif(RowFailed, array_length(RowFailed) > 0)
    by Hour = bin(TimeGenerated, 1h), ResourceId = tolower(_ResourceId),
       SessionHostName = tolower(SessionHostName), SessionHostResourceId = tolower(SessionHostResourceId)
| project Hour, ResourceId, SessionHostName, SessionHostResourceId, Samples, AvailableSamples,
    UnavailableSamples, ShutdownSamples, UpgradingSamples, LastStatus = Status, AgentVersion,
    SxSStackVersion, OSVersion, AllowNewSessions = tostring(AllowNewSessions), UpgradeState,
    UpgradeErrorMsg = substring(UpgradeErrorMsg, 0, 300), LastHeartBeat = tostring(LastHeartBeat),
    MaxActiveSessions, MaxInactiveSessions, FailedCheckSamples, LastFailedChecks
""".strip()


AUTOSCALE_COLUMNS = (
    "TimeGenerated", "CorrelationId", "ScalingPlanResourceId", "HostPoolId", "ResultType",
    "ScalingReasonMessage", "ConfigScheduleName", "ConfigSchedulePhase",
    "MaxSessionLimitPerSessionHost", "ConfigCapacityThresholdPercent",
    "ConfigMinActiveSessionHostsPercent", "TotalSessionHostCount", "UnhealthySessionHostCount",
    "ExcludedSessionHostCount", "ActiveSessionHostCount", "SessionCount",
    "SessionOccupancyPercent", "ActiveSessionHostsPercent",
)


def autoscale_query(start: datetime, end: datetime) -> str:
    return f"""
WVDAutoscaleEvaluationPooled
| where TimeGenerated >= datetime({_kql_time(start)}) and TimeGenerated < datetime({_kql_time(end)})
| project TimeGenerated, CorrelationId, ScalingPlanResourceId = tolower(ScalingPlanResourceId),
    HostPoolId = tolower(_ResourceId), ResultType,
    ScalingReasonMessage = substring(ScalingReasonMessage, 0, 500), ConfigScheduleName,
    ConfigSchedulePhase, MaxSessionLimitPerSessionHost, ConfigCapacityThresholdPercent,
    ConfigMinActiveSessionHostsPercent, TotalSessionHostCount, UnhealthySessionHostCount,
    ExcludedSessionHostCount, ActiveSessionHostCount, SessionCount, SessionOccupancyPercent,
    ActiveSessionHostsPercent
""".strip()


# Counters the AVD Insights data collection rule sends (Microsoft's
# "microsoft-avdi-*" DCR). Object and counter names are matched as the DCR
# writes them; per-session and per-process counters are rolled up per host.
PERF_COUNTERS = {
    "cpu_percent": ("Processor Information", "% Processor Time", "_Total"),
    "available_mb": ("Memory", "Available Mbytes", ""),
    "disk_queue": ("LogicalDisk", "Avg. Disk Queue Length", "C:"),
    "input_delay_ms": ("User Input Delay per Session", "Max Input Delay", ""),
    "tcp_rtt_ms": ("RemoteFX Network", "Current TCP RTT", ""),
    "udp_rtt_ms": ("RemoteFX Network", "Current UDP RTT", ""),
}

HOST_PERF_COLUMNS = (
    "Hour", "ResourceId", "Computer", "CpuAvg", "CpuMax", "AvailableMbAvg", "AvailableMbMin",
    "DiskQueueAvg", "InputDelayP95", "InputDelayMax", "TcpRttAvg", "UdpRttAvg", "Samples",
)


def host_perf_query(start: datetime, end: datetime, vm_ids: Iterable[str]) -> str:
    """Hourly session host performance from Perf.

    Reads either counter family: the AVD Insights rule's (``Processor
    Information``, ``Available Mbytes``, ``LogicalDisk(C:)``, input delay)
    and a baseline Azure Monitor Agent rule's (``Processor(_Total)``,
    ``Available MBytes``, ``PhysicalDisk(_Total)``), so a workspace fed by a
    general-purpose rule still yields CPU, memory and disk queue; only input
    delay needs the AVD rule. Filtered to the session host VMs so a shared
    workspace's other VMs are never read. Returns nothing (not an error)
    until a rule sends the counters.
    """
    ids = sorted({lower_id(item) for item in vm_ids if lower_id(item)})
    listed = ", ".join(_kql_string(item) for item in ids) or "''"
    return f"""
let hosts = dynamic([{listed}]);
Perf
| where TimeGenerated >= datetime({_kql_time(start)}) and TimeGenerated < datetime({_kql_time(end)})
| where tolower(_ResourceId) in (hosts)
| where (ObjectName in ("Processor Information", "Processor") and CounterName == "% Processor Time" and InstanceName == "_Total")
    or (ObjectName == "Memory" and CounterName =~ "Available Mbytes")
    or (ObjectName == "LogicalDisk" and CounterName == "Avg. Disk Queue Length" and InstanceName == "C:")
    or (ObjectName == "PhysicalDisk" and CounterName == "Avg. Disk Queue Length" and InstanceName == "_Total")
    or (ObjectName == "User Input Delay per Session" and CounterName == "Max Input Delay")
    or (ObjectName == "RemoteFX Network" and CounterName in ("Current TCP RTT", "Current UDP RTT"))
| extend Metric = case(
    CounterName == "% Processor Time", "cpu",
    CounterName =~ "Available Mbytes", "mem",
    CounterName == "Avg. Disk Queue Length", "disk",
    CounterName == "Max Input Delay", "input",
    CounterName == "Current TCP RTT", "tcp",
    CounterName == "Current UDP RTT", "udp", "")
| summarize CpuAvg = avgif(CounterValue, Metric == "cpu"), CpuMax = maxif(CounterValue, Metric == "cpu"),
    AvailableMbAvg = avgif(CounterValue, Metric == "mem"), AvailableMbMin = minif(CounterValue, Metric == "mem"),
    DiskQueueAvg = avgif(CounterValue, Metric == "disk"),
    InputDelayP95 = percentile(iff(Metric == "input", CounterValue, real(null)), 95),
    InputDelayMax = maxif(CounterValue, Metric == "input"),
    TcpRttAvg = avgif(CounterValue, Metric == "tcp"), UdpRttAvg = avgif(CounterValue, Metric == "udp"),
    Samples = count()
    by Hour = bin(TimeGenerated, 1h), ResourceId = tolower(_ResourceId), Computer = tolower(Computer)
""".strip()


def build_stream_query(stream: str, start: datetime, end: datetime, *, lookahead_hours: int, vm_ids: Iterable[str]) -> str:
    if stream == STREAM_CONNECTIONS:
        return connections_query(start, end, lookahead_hours)
    if stream == STREAM_ERRORS:
        return errors_query(start, end)
    if stream == STREAM_HOST_HEALTH:
        return host_health_query(start, end)
    if stream == STREAM_AUTOSCALE:
        return autoscale_query(start, end)
    if stream == STREAM_HOST_PERF:
        return host_perf_query(start, end, vm_ids)
    raise ValueError(f"Unknown AVD stream {stream!r}")


# ---------------------------------------------------------------- parsing


def query_rows(payload: Mapping[str, Any], required: Iterable[str]) -> list[dict[str, Any]]:
    """Rows of a Log Analytics response as dicts; raises on missing columns."""
    tables = payload.get("tables") or []
    if not tables:
        return []
    table = tables[0]
    columns = [text(column.get("name")) for column in table.get("columns") or []]
    missing = [name for name in required if name not in columns]
    if missing:
        raise ValueError(f"Unexpected Log Analytics columns; missing {missing}")
    return [dict(zip(columns, row)) for row in table.get("rows") or []]


def classify_connection(started: datetime | None, connected: datetime | None, completed: datetime | None, errors: int, collected_at: datetime) -> str:
    """succeeded: reached Connected. in_progress: no Connected yet, no error,
    not Completed and younger than the grace period. failed: everything else
    (an error, or Completed / abandoned without ever connecting)."""
    if connected is not None:
        return OUTCOME_SUCCEEDED
    if errors == 0 and completed is None and started is not None and collected_at - started < IN_PROGRESS_GRACE:
        return OUTCOME_IN_PROGRESS
    return OUTCOME_FAILED


def _milliseconds(later: datetime | None, earlier: datetime | None) -> float | None:
    if later is None or earlier is None or later < earlier:
        return None
    return round((later - earlier).total_seconds() * 1000.0, 1)


def parse_connections(payload: Mapping[str, Any], *, workspace_id: str, collected_at: datetime) -> list[dict[str, Any]]:
    records = []
    for row in query_rows(payload, CONNECTION_COLUMNS):
        correlation = text(row.get("CorrelationId")).lower()
        started = utc(row.get("StartedAt"))
        if not correlation or started is None:
            continue
        connected = utc(row.get("ConnectedAt"))
        completed = utc(row.get("CompletedAt"))
        errors = integer(row.get("ErrorCount")) or 0
        outcome = classify_connection(started, connected, completed, errors, collected_at)
        resource_id = lower_id(row.get("ResourceId"))
        udp_type = text(row.get("UdpType"))
        records.append(
            {
                "workspaceId": workspace_id,
                "correlationId": correlation,
                "hostPoolId": host_pool_of(resource_id),
                "sourceResourceId": resource_id,
                "userName": text(row.get("UserName")).lower(),
                "sessionHostName": short_host_name(row.get("SessionHostName")),
                "sessionHostVmId": text(row.get("SessionHostVmId")).lower(),
                "hostPoolType": text(row.get("SessionHostPoolType")),
                "startedAt": started,
                "connectedAt": connected,
                "completedAt": completed,
                "lastSeenAt": utc(row.get("LastSeen")),
                "outcome": outcome,
                "timeToConnectMs": _milliseconds(connected, started),
                "timeToFirstFrameMs": _milliseconds(utc(row.get("FirstFrameAt")), started),
                "sessionSeconds": (
                    round((completed - connected).total_seconds(), 1)
                    if connected is not None and completed is not None and completed >= connected
                    else None
                ),
                "logonMs": number(row.get("LogonMs")),
                "groupPolicyMs": number(row.get("GroupPolicyMs")),
                "newSession": bool(truthy(row.get("NewSession"))),
                "shellReadyMs": number(row.get("ShellReadyMs")),
                "profileLoadMs": number(row.get("ProfileLoadMs")),
                "credentialPromptMs": number(row.get("CredentialPromptMs")),
                "clientOs": text(row.get("ClientOS")),
                "clientType": text(row.get("ClientType")),
                "clientVersion": text(row.get("ClientVersion")),
                "transportType": text(row.get("TransportType")),
                "udpType": udp_type,
                "shortpath": bool(udp_type) or text(row.get("TransportType")).lower().startswith("shortpath"),
                "gatewayRegion": text(row.get("GatewayRegion")),
                "connectionType": text(row.get("ConnectionType")),
                "resourceAlias": text(row.get("ResourceAlias")),
                "errorCount": errors,
                "firstErrorSymbolic": text(row.get("FirstErrorSymbolic")),
                "firstErrorService": truthy(row.get("FirstErrorService")),
                "disconnectSymbolic": text(row.get("DisconnectSymbolic")),
                "rttP50Ms": number(row.get("RttP50")),
                "rttP95Ms": number(row.get("RttP95")),
                "bandwidthP50Kbps": number(row.get("BandwidthP50")),
                "networkSamples": integer(row.get("NetworkSamples")) or 0,
            }
        )
    return records


def parse_errors(payload: Mapping[str, Any], *, workspace_id: str) -> list[dict[str, Any]]:
    records = []
    for row in query_rows(payload, ERROR_COLUMNS):
        occurred = utc(row.get("TimeGenerated"))
        if occurred is None:
            continue
        resource_id = lower_id(row.get("ResourceId"))
        records.append(
            {
                "workspaceId": workspace_id,
                "occurredAt": occurred,
                "correlationId": text(row.get("CorrelationId")).lower(),
                "sourceResourceId": resource_id,
                "hostPoolId": host_pool_of(resource_id),
                "userName": text(row.get("UserName")).lower(),
                "activityType": text(row.get("ActivityType")),
                "source": text(row.get("Source")),
                "code": text(row.get("Code")),
                "codeSymbolic": text(row.get("CodeSymbolic")),
                "message": text(row.get("Message"), 1000),
                "serviceError": bool(truthy(row.get("ServiceError"))),
                "operation": text(row.get("Operation")),
            }
        )
    return records


def _failed_checks(value: Any) -> list[dict[str, str]]:
    items = _json(value)
    if not isinstance(items, list):
        return []
    result = []
    for item in items:
        name, _, message = text(item).partition("|")
        result.append({"check": name, "label": HEALTH_CHECK_LABELS.get(name, f"Check {name}"), "message": message})
    return result


def parse_host_health(payload: Mapping[str, Any], *, workspace_id: str) -> list[dict[str, Any]]:
    records = []
    for row in query_rows(payload, HOST_HEALTH_COLUMNS):
        hour = utc(row.get("Hour"))
        name = short_host_name(row.get("SessionHostName"))
        if hour is None or not name:
            continue
        resource_id = lower_id(row.get("ResourceId"))
        records.append(
            {
                "workspaceId": workspace_id,
                "hour": hour,
                "hostPoolId": host_pool_of(resource_id),
                "sessionHostName": name,
                "vmResourceId": lower_id(row.get("SessionHostResourceId")),
                "samples": integer(row.get("Samples")) or 0,
                "availableSamples": integer(row.get("AvailableSamples")) or 0,
                "unavailableSamples": integer(row.get("UnavailableSamples")) or 0,
                "shutdownSamples": integer(row.get("ShutdownSamples")) or 0,
                "upgradingSamples": integer(row.get("UpgradingSamples")) or 0,
                "lastStatus": text(row.get("LastStatus")),
                "agentVersion": text(row.get("AgentVersion")),
                "sxsStackVersion": text(row.get("SxSStackVersion")),
                "osVersion": text(row.get("OSVersion")),
                "allowNewSessions": truthy(row.get("AllowNewSessions")),
                "upgradeState": text(row.get("UpgradeState")),
                "upgradeError": text(row.get("UpgradeErrorMsg"), 300),
                "lastHeartbeat": utc(row.get("LastHeartBeat")),
                "maxActiveSessions": integer(row.get("MaxActiveSessions")) or 0,
                "maxInactiveSessions": integer(row.get("MaxInactiveSessions")) or 0,
                "failedCheckSamples": integer(row.get("FailedCheckSamples")) or 0,
                "failedChecks": _failed_checks(row.get("LastFailedChecks")),
            }
        )
    return records


def parse_autoscale(payload: Mapping[str, Any], *, workspace_id: str) -> list[dict[str, Any]]:
    records = []
    for row in query_rows(payload, AUTOSCALE_COLUMNS):
        evaluated = utc(row.get("TimeGenerated"))
        if evaluated is None:
            continue
        records.append(
            {
                "workspaceId": workspace_id,
                "evaluatedAt": evaluated,
                "correlationId": text(row.get("CorrelationId")).lower(),
                "scalingPlanId": lower_id(row.get("ScalingPlanResourceId")),
                "hostPoolId": host_pool_of(row.get("HostPoolId")) or lower_id(row.get("HostPoolId")),
                "resultType": text(row.get("ResultType")),
                "reason": text(row.get("ScalingReasonMessage"), 500),
                "scheduleName": text(row.get("ConfigScheduleName")),
                "phase": text(row.get("ConfigSchedulePhase")),
                "maxSessionLimit": integer(row.get("MaxSessionLimitPerSessionHost")),
                "capacityThresholdPercent": number(row.get("ConfigCapacityThresholdPercent")),
                "minActiveHostsPercent": number(row.get("ConfigMinActiveSessionHostsPercent")),
                "totalHosts": integer(row.get("TotalSessionHostCount")),
                "unhealthyHosts": integer(row.get("UnhealthySessionHostCount")),
                "excludedHosts": integer(row.get("ExcludedSessionHostCount")),
                "activeHosts": integer(row.get("ActiveSessionHostCount")),
                "sessions": integer(row.get("SessionCount")),
                "occupancyPercent": number(row.get("SessionOccupancyPercent")),
                "activeHostsPercent": number(row.get("ActiveSessionHostsPercent")),
            }
        )
    return records


def parse_host_perf(payload: Mapping[str, Any], *, workspace_id: str) -> list[dict[str, Any]]:
    records = []
    for row in query_rows(payload, HOST_PERF_COLUMNS):
        hour = utc(row.get("Hour"))
        vm_id = lower_id(row.get("ResourceId"))
        if hour is None or not vm_id:
            continue
        records.append(
            {
                "workspaceId": workspace_id,
                "hour": hour,
                "vmResourceId": vm_id,
                "computer": short_host_name(row.get("Computer")),
                "cpuAvg": number(row.get("CpuAvg")),
                "cpuMax": number(row.get("CpuMax")),
                "availableMbAvg": number(row.get("AvailableMbAvg")),
                "availableMbMin": number(row.get("AvailableMbMin")),
                "diskQueueAvg": number(row.get("DiskQueueAvg")),
                "inputDelayP95Ms": number(row.get("InputDelayP95")),
                "inputDelayMaxMs": number(row.get("InputDelayMax")),
                "tcpRttAvgMs": number(row.get("TcpRttAvg")),
                "udpRttAvgMs": number(row.get("UdpRttAvg")),
                "samples": integer(row.get("Samples")) or 0,
            }
        )
    return records


def parse_stream(stream: str, payload: Mapping[str, Any], *, workspace_id: str, collected_at: datetime) -> list[dict[str, Any]]:
    if stream == STREAM_CONNECTIONS:
        return parse_connections(payload, workspace_id=workspace_id, collected_at=collected_at)
    if stream == STREAM_ERRORS:
        return parse_errors(payload, workspace_id=workspace_id)
    if stream == STREAM_HOST_HEALTH:
        return parse_host_health(payload, workspace_id=workspace_id)
    if stream == STREAM_AUTOSCALE:
        return parse_autoscale(payload, workspace_id=workspace_id)
    if stream == STREAM_HOST_PERF:
        return parse_host_perf(payload, workspace_id=workspace_id)
    raise ValueError(f"Unknown AVD stream {stream!r}")


# ---------------------------------------------------------------- query errors

_MISSING_TABLE = re.compile(r"(failed to resolve (table|scalar expression)|SEM0100|PathNotFound)", re.IGNORECASE)


def classify_query_error(message: str) -> str:
    """``forbidden`` (no Log Analytics Reader), ``missing_table`` (the
    diagnostic category was never enabled, so the table does not exist yet)
    or ``error``."""
    lowered = message.lower()
    if "http 403" in lowered or "insufficientaccess" in lowered or "authorizationfailed" in lowered:
        return "forbidden"
    if "http 400" in lowered and _MISSING_TABLE.search(message):
        return "missing_table"
    return "error"


@dataclass(frozen=True)
class AvdConfig:
    backfill_days: int = 30
    connection_recompute_hours: int = 48
    event_overlap_hours: int = 2
    chunk_hours: int = 24
    connection_lookahead_hours: int = 24
    retention_days: int = 395
    max_diagnostic_calls: int = 400

    @classmethod
    def from_settings(cls, settings: Any) -> "AvdConfig":
        def value(name: str, default: int) -> int:
            try:
                return max(1, int(getattr(settings, name, default)))
            except (TypeError, ValueError):
                return default

        return cls(
            backfill_days=value("avd_backfill_days", cls.backfill_days),
            connection_recompute_hours=value("avd_connection_recompute_hours", cls.connection_recompute_hours),
            event_overlap_hours=value("avd_event_overlap_hours", cls.event_overlap_hours),
            chunk_hours=value("avd_chunk_hours", cls.chunk_hours),
            connection_lookahead_hours=value("avd_connection_lookahead_hours", cls.connection_lookahead_hours),
            retention_days=value("avd_retention_days", cls.retention_days),
            max_diagnostic_calls=value("avd_max_diagnostic_calls", cls.max_diagnostic_calls),
        )

    def overlap_for(self, stream: str) -> int:
        return self.connection_recompute_hours if stream == STREAM_CONNECTIONS else self.event_overlap_hours
