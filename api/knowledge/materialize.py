"""Materialization: run the adapters over a pinned source version and publish a generation.

Runs as a job (api/jobs.py knowledge-materialize), never inside an HTTP
request and never inside the DuckDB writer lease. The pinned version is the
newest approved analytics publication; in direct mode it is "direct" plus the
time, which is honest about what was read.
"""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Callable

from .adapters import ExtractContext, extract_avd, extract_flows, extract_recommendations, extract_sql
from .models import AdapterResult, Generation
from .store import KnowledgeStore

_logger = logging.getLogger(__name__)

Adapter = Callable[[Any, ExtractContext], AdapterResult]

ADAPTERS: dict[str, Adapter] = {
    "sql": extract_sql,
    "avd": extract_avd,
    "recommendations": extract_recommendations,
    "flows": extract_flows,
}


def pinned_publication(database: Any) -> tuple[str, datetime | None]:
    """(publication id, generated at) of the newest approved publication, or a direct-mode stamp."""
    lookup = getattr(database, "latest_analytics_publication", None)
    if lookup is not None:
        try:
            publication = lookup()
        except Exception as error:  # noqa: BLE001 - operational store may be absent in dev
            _logger.warning("knowledge: publication lookup failed: %s", error)
            publication = None
        if publication:
            generated = publication.get("generatedAt")
            stamp = generated if isinstance(generated, datetime) else None
            return f"publication:{publication.get('version')}", stamp
    now = datetime.now(timezone.utc)
    return f"direct:{now.strftime('%Y%m%dT%H%M%SZ')}", now


def materialize(
    database: Any,
    store: KnowledgeStore,
    *,
    tenant_id: str,
    adapters: dict[str, Adapter] | None = None,
) -> Generation:
    """Extract with every adapter and apply the results as one generation."""
    publication_id, observed_at = pinned_publication(database)
    results: list[AdapterResult] = []
    for name, adapter in (adapters or ADAPTERS).items():
        context = ExtractContext(tenant_id=tenant_id, source_version=publication_id, observed_at=observed_at)
        try:
            result = adapter(database, context)
        except Exception as error:  # noqa: BLE001 - one adapter's failure must not delete another's edges
            _logger.exception("knowledge adapter %s failed", name)
            result = AdapterResult(adapter=name, adapter_version="?", source_version=publication_id, complete=False, warnings=[f"adapter failed: {error}"])
        results.append(result)
        _logger.info("knowledge adapter %s: %s", name, result.summary())
    generation = store.apply(tenant_id, results, publication_id=publication_id)
    _logger.info("knowledge generation %s active: %d entities, %d assertions", generation.generation_id, generation.entity_count, generation.assertion_count)
    return generation
