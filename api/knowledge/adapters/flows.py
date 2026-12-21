"""VNet flow-log adapter: which VMs talk to which, from Traffic Analytics.

Contract: docs/ESTATE-MAP.md §1. One KQL query against the workspace named
by ``FLUX_KNOWLEDGE_FLOW_WORKSPACE_ID`` (``NTANetAnalytics``, allowed flow
logs), summarised server-side to one row per edge:

- VM -> VM: keyed by (initiating VM, receiving VM); a pair seen both ways is
  two edges.
- VM <-> non-VM: keyed by (VM, external group), either direction, with the
  directions seen reported in the evidence.

Stability rule: the assertion carries only identity, source and method, so
~15k edges do not version on every run. Flow counts, bytes, ports and the
seen-window live in the evidence summary, which the store upserts.

Completeness: only a successful, untruncated query is complete and declares
``vnet_flows``; an unset workspace, a disabled integration, a failed query or
a partial result closes nothing.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Protocol

from ..models import CONFIDENCE_EXACT, AdapterResult
from .common import ExtractContext

_logger = logging.getLogger(__name__)

ADAPTER = "flows"
ADAPTER_VERSION = "1"
SOURCE_FLOWS = "vnet_flows"
METHOD = "ntanetanalytics@v1"
VM_TYPE = "microsoft.compute/virtualmachines"
# Result bound. At 30 days prod returns ~16k rows (~7.5 MB); the cap sits
# well under the Log Analytics limits (500k rows / 64 MB). Hitting it means
# the answer is truncated, so the run is incomplete.
MAX_ROWS = 100_000
TOP_PORTS = 5

# FlowType -> external group (docs/ESTATE-MAP.md §1). Order matters only for readability.
EXTERNAL_GROUPS: dict[str, tuple[str, str]] = {
    "ExternalPublic": ("internet", "Internet"),
    "AzurePublic": ("azure-services", "Azure services"),
    "UnknownPrivate": ("private-unknown", "Private, unknown (on-premises or unmapped)"),
    "MaliciousFlow": ("malicious", "Malicious"),
}
_GROUP_NAMES = {group: name for group, name in EXTERNAL_GROUPS.values()}
_DIRECTIONS = {"out", "in", "both"}
_VM_KEY = re.compile(r"^/subscriptions/[^/]+/resourcegroups/[^/]+/providers/microsoft\.compute/virtualmachines/[^/]+$")
_COLUMNS = ("Src", "Dst", "Direction", "Flows", "Bytes", "FirstSeen", "LastSeen", "Ports")


class QueryClient(Protocol):
    def query(self, kql: str) -> dict[str, Any]: ...


class FlowSourceUnavailable(RuntimeError):
    """The workspace cannot be read in this environment (integration off, no credential)."""


def _vm_key_kql(subscription: str, vm: str) -> str:
    # SrcVm / DestVm are "<resource group>/<vm name>"; the subscription is a separate column.
    return (
        f"iff(isempty({vm}), '', tolower(strcat('/subscriptions/', {subscription}, '/resourceGroups/', "
        f"tostring(split({vm}, '/')[0]), '/providers/Microsoft.Compute/virtualMachines/', tostring(split({vm}, '/')[1]))))"
    )


def flow_query(days: int, min_flows: int, max_rows: int = MAX_ROWS) -> str:
    """The one summarised query. Returns at most ``max_rows + 1`` rows so truncation is detectable."""
    days = int(days)
    min_flows = int(min_flows)
    max_rows = int(max_rows)
    if days < 1 or min_flows < 0 or max_rows < 1:
        raise ValueError("days >= 1, min_flows >= 0 and max_rows >= 1 are required")
    groups = ", ".join(f"FlowType == '{flow_type}', '{group}'" for flow_type, (group, _) in EXTERNAL_GROUPS.items())
    return f"""
let lookback = {days}d;
let minFlows = {min_flows};
let perPort = materialize(
    NTANetAnalytics
    | where TimeGenerated > ago(lookback)
    | where SubType == 'FlowLog' and FlowStatus == 'Allowed'
    | extend SrcKey = {_vm_key_kql('SrcSubscription', 'SrcVm')},
             DstKey = {_vm_key_kql('DestSubscription', 'DestVm')}
    | extend ExternalGroup = case({groups}, '')
    // VM -> VM keeps the initiator as subject; VM <-> external puts the VM first either way.
    | extend Src = iff(isnotempty(SrcKey), SrcKey, DstKey),
             Dst = case(isnotempty(SrcKey) and isnotempty(DstKey), DstKey,
                        isnotempty(ExternalGroup) and (isnotempty(SrcKey) or isnotempty(DstKey)), strcat('external:', ExternalGroup),
                        ''),
             Out = isnotempty(SrcKey)
    | where isnotempty(Dst)
    | extend RowBytes = tolong(BytesSrcToDest) + tolong(BytesDestToSrc)
    // Both NICs log a VM-to-VM flow: the sender as outbound, the receiver as
    // inbound. The larger side is the flow count, so it is not doubled, and
    // stays right when only one side has flow logging.
    | summarize InFlows = sum(tolong(AllowedInFlows)), OutFlows = sum(tolong(AllowedOutFlows)),
                InBytes = sumif(RowBytes, tolong(AllowedInFlows) > 0), OutBytes = sumif(RowBytes, tolong(AllowedOutFlows) > 0),
                FirstSeen = min(FlowStartTime), LastSeen = max(FlowEndTime),
                OutRows = countif(Out), InRows = countif(not(Out))
                by Src, Dst, Port = strcat(L4Protocol, '/', DestPort)
    | extend PortFlows = max_of(InFlows, OutFlows), PortBytes = max_of(InBytes, OutBytes)
);
let topPorts = perPort
    | where PortFlows > 0
    | sort by Src asc, Dst asc, PortFlows desc, Port asc
    | extend Rank = row_number(1, Src != prev(Src) or Dst != prev(Dst))
    | where Rank <= {TOP_PORTS}
    | summarize Ports = make_list(bag_pack('port', Port, 'flows', PortFlows)) by Src, Dst;
perPort
| summarize Flows = sum(PortFlows), Bytes = sum(PortBytes), FirstSeen = min(FirstSeen), LastSeen = max(LastSeen),
            OutRows = sum(OutRows), InRows = sum(InRows)
            by Src, Dst
| where Flows >= minFlows
| extend Direction = case(OutRows > 0 and InRows > 0, 'both', OutRows > 0, 'out', 'in')
| join kind=leftouter topPorts on Src, Dst
| project Src, Dst, Direction, Flows, Bytes, FirstSeen, LastSeen, Ports
| take {max_rows + 1}
""".strip()


def _default_client(database: Any, workspace_id: str) -> QueryClient:
    """Log Analytics client on the Flux identity. Imported lazily: api.jobs is heavy."""
    from ...avd_job import LogAnalyticsClient
    from ...jobs import _credential

    integration = database.integration()
    if not integration.get("enabled"):
        raise FlowSourceUnavailable("the Azure integration is disabled")
    return LogAnalyticsClient(_credential(integration), workspace_id)


# Replaced in tests; production reads Log Analytics with the managed identity.
client_factory: Callable[[Any, str], QueryClient] = _default_client


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return 0


def _ports(value: Any) -> list[str]:
    """Top destination ports ("PROTO/port") by flows, highest first, ties by name."""
    if isinstance(value, str):
        try:
            value = json.loads(value) if value.strip() else []
        except ValueError:
            return []
    if not isinstance(value, list):
        return []
    ranked: list[tuple[int, str]] = []
    for item in value:
        if isinstance(item, dict) and item.get("port"):
            ranked.append((_int(item.get("flows")), str(item["port"])))
        elif isinstance(item, str) and item:
            ranked.append((0, item))
    ranked.sort(key=lambda pair: (-pair[0], pair[1]))
    return [port for _, port in ranked[:TOP_PORTS]]


def _rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    tables = payload.get("tables") or []
    if not tables:
        return []
    table = tables[0]
    columns = [str(column.get("name") or "") for column in table.get("columns") or []]
    missing = [name for name in _COLUMNS if name not in columns]
    if missing:
        raise ValueError(f"unexpected Log Analytics columns; missing {missing}")
    return [dict(zip(columns, row)) for row in table.get("rows") or []]


def _partial_error(payload: dict[str, Any]) -> str:
    """A 200 response can still carry an error (``PartialError``): the rows are then incomplete."""
    error = payload.get("error")
    if not error:
        return ""
    if isinstance(error, dict):
        code = str(error.get("code") or "error")
        message = str(error.get("message") or "")
        inner = error.get("details") or []
        if inner and isinstance(inner, list) and isinstance(inner[0], dict):
            message = f"{message} {inner[0].get('code') or ''} {inner[0].get('message') or ''}".strip()
        return f"{code}: {message}"[:240]
    return str(error)[:240]


def _incomplete(result: AdapterResult, warning: str) -> AdapterResult:
    result.complete = False
    result.source_systems = frozenset()
    result.warnings.append(warning)
    return result


def extract(
    database: Any,
    context: ExtractContext,
    *,
    workspace_id: str | None = None,
    days: int | None = None,
    min_flows: int | None = None,
    client: QueryClient | None = None,
) -> AdapterResult:
    from ... import config

    settings = config.settings
    workspace = str(workspace_id if workspace_id is not None else getattr(settings, "knowledge_flow_workspace_id", "") or "").strip()
    days = int(days if days is not None else getattr(settings, "knowledge_flow_days", 30))
    min_flows = int(min_flows if min_flows is not None else getattr(settings, "knowledge_flow_min_flows", 1))
    result = AdapterResult(adapter=ADAPTER, adapter_version=ADAPTER_VERSION, source_version=context.source_version, source_systems=frozenset())

    if not workspace:
        return _incomplete(result, "FLUX_KNOWLEDGE_FLOW_WORKSPACE_ID is not set; no flow edges were read or closed")
    try:
        client = client or client_factory(database, workspace)
    except Exception as error:  # noqa: BLE001 - no credential means no read, never a failed generation
        _logger.warning("knowledge flows adapter: workspace unavailable: %s", error)
        return _incomplete(result, f"flow workspace unavailable: {str(error)[:160]}; nothing was closed")
    try:
        payload = client.query(flow_query(days, min_flows))
        rows = _rows(payload or {})
    except Exception as error:  # noqa: BLE001 - a failed query must not close earlier edges
        _logger.warning("knowledge flows adapter: query failed: %s", error)
        return _incomplete(result, f"flow query failed: {str(error)[:160]}; nothing was closed")

    complete = True
    partial = _partial_error(payload or {})
    if partial:
        complete = False
        result.warnings.append(f"flow query returned a partial result ({partial}); nothing was closed")
    if len(rows) > MAX_ROWS:
        complete = False
        result.warnings.append(f"flow query hit the {MAX_ROWS}-row cap; the result is truncated and nothing was closed")
        rows = rows[:MAX_ROWS]

    skipped_ids = skipped_small = skipped_self = 0
    for row in rows:
        src = str(row.get("Src") or "").strip().lower()
        dst = str(row.get("Dst") or "").strip().lower()
        flows = _int(row.get("Flows"))
        if not _VM_KEY.match(src):
            skipped_ids += 1
            continue
        group = dst[len("external:"):] if dst.startswith("external:") else ""
        if group:
            if group not in _GROUP_NAMES:
                skipped_ids += 1
                continue
        elif not _VM_KEY.match(dst):
            skipped_ids += 1
            continue
        if src == dst:
            skipped_self += 1
            continue
        if flows < min_flows:
            skipped_small += 1
            continue
        direction = str(row.get("Direction") or "").lower()
        if not group:
            direction = "out"  # the subject started the traffic
        elif direction not in _DIRECTIONS:
            direction = "both"

        subject = context.resource_entity(src, name=src.rsplit("/", 1)[-1], resource_type=VM_TYPE)
        if group:
            target = context.custom_entity("external", f"external:{group}", _GROUP_NAMES[group], properties={"group": group})
        else:
            target = context.resource_entity(dst, name=dst.rsplit("/", 1)[-1], resource_type=VM_TYPE)
        if subject is None or target is None:
            skipped_ids += 1
            continue
        evidence = context.evidence(
            SOURCE_FLOWS, f"workspace={workspace}&src={src}&dst={dst}",
            summary={
                "flows": flows,
                "bytes": _int(row.get("Bytes")),
                "ports": _ports(row.get("Ports")),
                "firstSeen": str(row.get("FirstSeen") or ""),
                "lastSeen": str(row.get("LastSeen") or ""),
                "days": days,
                "direction": direction,
            },
        )
        result.assertions.append(
            context.assert_edge(
                subject.entity_id, "TALKS_TO", target.entity_id,
                source_system=SOURCE_FLOWS, source_record=f"{src}|{dst}", method_version=METHOD,
                confidence_level=CONFIDENCE_EXACT, confidence_reasons=["allowed traffic in VNet flow logs (Traffic Analytics)"],
                evidence_ids=[evidence],
            )
        )
    if skipped_ids:
        result.warnings.append(f"{skipped_ids} flow rows had an unrecognised VM id or group and were skipped")
    if skipped_self:
        result.warnings.append(f"{skipped_self} flow rows were a VM talking to itself and were skipped")
    if skipped_small:
        result.warnings.append(f"{skipped_small} flow pairs were below {min_flows} flows and were skipped")

    result.complete = complete
    if complete:
        result.source_systems = frozenset({SOURCE_FLOWS})
    result.entities = context.entities()
    result.evidence = context.evidence_refs()
    return result
