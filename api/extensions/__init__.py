"""Optional features the core application never names.

Each module in this package describes one feature with a module-level
``FEATURE``. The core reaches a feature only through the helpers below, so
deleting a feature's module here (and the modules it names) removes the
feature with no other edit. A feature whose ``enabled`` is false is skipped.

Feature modules are imported while api.database is being imported, so they
must not import api.database or api.main at module level.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import importlib
import pkgutil
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class FreshnessSource:
    """One row in Administration -> Jobs for a job the feature runs."""

    label: str
    stale_after_hours: float
    cadence_hours: float
    schedule: str
    # UTC (hour, minute) of a daily job, used for the next expected run.
    daily_at: tuple[int, int] | None = None


@dataclass(frozen=True)
class Feature:
    name: str
    enabled: bool = True
    # A FluxDatabase mixin; the host provides operational_connect.
    database_mixin: type | None = None
    # PostgreSQL/DuckDB DDL run after the core operational schema. Statements
    # are split on semicolons, so comments must not contain one.
    operational_schema: str = ""
    # Returns an APIRouter. Called once api.main has its limiter, which route
    # modules may look up on api.main.
    router: Callable[[], Any] | None = None
    # source -> FreshnessSource, and a reader returning, per source, the
    # (observed_at, row_count) of its newest run or None, on an operational
    # connection.
    freshness: Mapping[str, FreshnessSource] = field(default_factory=dict)
    latest_runs: Callable[[Any], Mapping[str, Any]] | None = None
    # source -> trigger name for jobs Administration may run on demand, and
    # the function that starts one: (trigger, database) -> response body.
    triggers: Mapping[str, str] = field(default_factory=dict)
    run_trigger: Callable[[str, Any], dict[str, Any]] | None = None
    # Called with (database, resources) after each successful inventory sync.
    after_inventory: Callable[[Any, list[dict[str, Any]]], None] | None = None


@lru_cache(maxsize=1)
def features() -> tuple[Feature, ...]:
    found = []
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda item: item.name):
        module = importlib.import_module(f"{__name__}.{info.name}")
        feature = getattr(module, "FEATURE", None)
        if isinstance(feature, Feature) and feature.enabled:
            found.append(feature)
    return tuple(found)


def database_mixins() -> tuple[type, ...]:
    return tuple(item.database_mixin for item in features() if item.database_mixin)


def operational_schema() -> str:
    return "".join(item.operational_schema for item in features())


def routers() -> list[Any]:
    return [item.router() for item in features() if item.router]


def freshness_sources() -> dict[str, FreshnessSource]:
    sources: dict[str, FreshnessSource] = {}
    for item in features():
        sources.update(item.freshness)
    return sources


def latest_runs(db: Any) -> dict[str, Any]:
    runs: dict[str, Any] = {}
    for item in features():
        if item.latest_runs:
            runs.update(item.latest_runs(db))
    return runs


def job_triggers() -> dict[str, str]:
    triggers: dict[str, str] = {}
    for item in features():
        triggers.update(item.triggers)
    return triggers


def _trigger_owner(trigger: str) -> Feature | None:
    for item in features():
        if item.run_trigger and trigger in item.triggers.values():
            return item
    return None


def runs_trigger(trigger: str) -> bool:
    return _trigger_owner(trigger) is not None


def run_trigger(trigger: str, database: Any) -> dict[str, Any]:
    owner = _trigger_owner(trigger)
    if owner is None or owner.run_trigger is None:
        raise KeyError(trigger)
    return owner.run_trigger(trigger, database)


def after_inventory(database: Any, resources: list[dict[str, Any]]) -> list[tuple[str, Exception]]:
    """Run every feature's inventory hook; one failing never stops another.
    Returns (feature name, error) for each failure."""
    failures = []
    for item in features():
        if item.after_inventory is None:
            continue
        try:
            item.after_inventory(database, resources)
        except Exception as error:
            failures.append((item.name, error))
    return failures


__all__ = [
    "Feature",
    "FreshnessSource",
    "after_inventory",
    "database_mixins",
    "features",
    "freshness_sources",
    "job_triggers",
    "latest_runs",
    "operational_schema",
    "routers",
    "run_trigger",
    "runs_trigger",
]
