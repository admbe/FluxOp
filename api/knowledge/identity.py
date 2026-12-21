"""Entity identity: ARM id normalization, parsing and stable entity keys.

Rules (spec §4, "Identity rules"): keys are scoped by tenant and provider;
Azure resource ids compare case-insensitively with the display value kept;
nested provider paths are parsed, not chopped; anything that is not an ARM id
is left alone. Name or IP similarity never produces an identity here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import uuid

PROVIDER_AZURE = "azure"

# Namespace for deterministic entity ids. Changing it re-keys every entity,
# which is a migration, not a tweak.
_NAMESPACE = uuid.UUID("6f1b6a3e-2d1c-4c58-9a0e-4f3c2b1a9d10")

_SLASHES = re.compile(r"/{2,}")


def normalize_arm_id(value: object) -> str:
    """Lower-cased, single-slash, no trailing slash ARM id; "" when empty."""
    text = str(value or "").strip()
    if not text:
        return ""
    text = _SLASHES.sub("/", text)
    if not text.startswith("/"):
        text = "/" + text
    return text.rstrip("/").lower()


@dataclass(frozen=True)
class ArmId:
    """A parsed ARM resource or scope id."""

    normalized: str
    subscription_id: str = ""
    resource_group: str = ""
    # (namespace/type, name) pairs from the outermost provider segment inward;
    # a nested resource such as .../servers/s/databases/d has two.
    segments: tuple[tuple[str, str], ...] = field(default_factory=tuple)

    @property
    def resource_type(self) -> str:
        """Full type of the innermost segment, e.g. microsoft.compute/virtualmachines."""
        if not self.segments:
            return ""
        namespace = self.segments[0][0].split("/", 1)[0]
        types = [self.segments[0][0].split("/", 1)[1]] if "/" in self.segments[0][0] else []
        types.extend(kind for kind, _ in self.segments[1:])
        return "/".join([namespace, *types])

    @property
    def name(self) -> str:
        return self.segments[-1][1] if self.segments else self.normalized.rsplit("/", 1)[-1]

    @property
    def subscription_scope(self) -> str:
        return f"/subscriptions/{self.subscription_id}" if self.subscription_id else ""

    @property
    def resource_group_scope(self) -> str:
        if self.subscription_id and self.resource_group:
            return f"/subscriptions/{self.subscription_id}/resourcegroups/{self.resource_group}"
        return ""

    @property
    def parent(self) -> str:
        """Nearest containing scope or parent resource id."""
        if len(self.segments) > 1:
            return self.normalized.rsplit("/", 2)[0]
        if self.segments:
            return self.resource_group_scope or self.subscription_scope
        if self.resource_group:
            return self.subscription_scope
        return ""

    @property
    def is_resource(self) -> bool:
        return bool(self.segments)


def parse_arm_id(value: object) -> ArmId | None:
    """Parse an ARM id; ``None`` when it is not one."""
    normalized = normalize_arm_id(value)
    if not normalized.startswith("/subscriptions/"):
        return None
    parts = normalized.split("/")[1:]
    subscription_id = parts[1] if len(parts) > 1 else ""
    resource_group = ""
    rest = parts[2:]
    if len(rest) >= 2 and rest[0] == "resourcegroups":
        resource_group = rest[1]
        rest = rest[2:]
    segments: list[tuple[str, str]] = []
    if rest and rest[0] == "providers":
        # /providers/<ns>/<type>/<name>[/<type>/<name>...][/providers/...]
        index = 1
        pending_ns = ""
        while index < len(rest):
            if rest[index] == "providers":
                index += 1
                pending_ns = ""
                continue
            if not pending_ns and (not segments or rest[index - 1] == "providers"):
                pending_ns = rest[index]
                index += 1
                continue
            if index + 1 >= len(rest):
                break
            kind, name = rest[index], rest[index + 1]
            segments.append((f"{pending_ns}/{kind}" if pending_ns else kind, name))
            pending_ns = ""
            index += 2
    return ArmId(
        normalized=normalized,
        subscription_id=subscription_id,
        resource_group=resource_group,
        segments=tuple(segments),
    )


def entity_id(tenant_id: str, provider: str, normalized_external_id: str) -> str:
    """Deterministic entity id for a (tenant, provider, external id) triple."""
    return str(uuid.uuid5(_NAMESPACE, f"{tenant_id}|{provider}|{normalized_external_id}"))


def assertion_id(tenant_id: str, subject_id: str, predicate: str, object_id: str, value: str, source_system: str) -> str:
    """Deterministic assertion identity: one per claim per source."""
    return str(uuid.uuid5(_NAMESPACE, f"a|{tenant_id}|{subject_id}|{predicate}|{object_id}|{value}|{source_system}"))


_TYPE_TO_ENTITY = {
    "microsoft.compute/virtualmachines": "vm",
    "microsoft.compute/disks": "disk",
    "microsoft.network/networkinterfaces": "nic",
    "microsoft.sqlvirtualmachine/sqlvirtualmachines": "sql_vm_registration",
    "microsoft.desktopvirtualization/hostpools": "host_pool",
    "microsoft.storage/storageaccounts": "storage_account",
    "microsoft.operationalinsights/workspaces": "log_workspace",
}


def entity_type_for(resource_type: str) -> str:
    """Resource subtype used for display and predicate validation."""
    return _TYPE_TO_ENTITY.get(str(resource_type or "").lower(), "resource")
