"""Scope resolution for knowledge reads.

Flux today grants readers the whole estate (api/auth.py: canRead is
all-or-nothing). This module still resolves an explicit scope per request so
every root, neighbour, count and cost figure is filtered through one place;
when per-subscription entitlements arrive they land here, not in the queries.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from .models import Entity


@dataclass(frozen=True)
class Scope:
    tenant_id: str
    # None means every subscription in the tenant; a set restricts to those.
    subscriptions: frozenset[str] | None = None
    actor: str = ""

    @classmethod
    def from_session(cls, tenant_id: str, session: dict[str, Any] | None) -> "Scope":
        permissions = (session or {}).get("permissions") or {}
        if not permissions.get("canRead"):
            return cls(tenant_id=tenant_id, subscriptions=frozenset(), actor=_actor(session))
        allowed = (session or {}).get("allowedSubscriptions")
        if isinstance(allowed, (list, tuple, set, frozenset)):
            return cls(tenant_id=tenant_id, subscriptions=frozenset(str(item).lower() for item in allowed), actor=_actor(session))
        return cls(tenant_id=tenant_id, subscriptions=None, actor=_actor(session))

    def allows(self, entity: Entity | None) -> bool:
        if entity is None:
            # An unresolved endpoint is shown only as an id, never as data.
            return True
        if self.subscriptions is None:
            return True
        if not entity.subscription_id:
            return False
        return entity.subscription_id.lower() in self.subscriptions

    def filter(self, entities: Iterable[Entity]) -> list[Entity]:
        return [entity for entity in entities if self.allows(entity)]

    @property
    def hash(self) -> str:
        """Stable token for cache keys: which scope a result was computed for."""
        if self.subscriptions is None:
            return "all"
        return ",".join(sorted(self.subscriptions)) or "none"


def _actor(session: dict[str, Any] | None) -> str:
    user = (session or {}).get("user") or {}
    return str(user.get("email") or user.get("id") or "")
