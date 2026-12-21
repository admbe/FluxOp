"""Knowledge store: PostgreSQL schema ``knowledge`` with its own small pool.

Separate from OperationalStore on purpose (spec §3, §12): graph queries and
materialization must never draw from the operational pool of eight, and a
knowledge outage must not touch ingestion. A DuckDB file backs local
development and the DuckDB-only test suite; contract tests run on real
PostgreSQL (FLUX_TEST_POSTGRES_URL).

Tables are created idempotently under an advisory lock, the same way
OperationalStore.init does, and the applied version is recorded in
``schema_migrations`` under a dated version string.
"""
from __future__ import annotations

from contextlib import contextmanager
import dataclasses
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import queue
import re
import ssl
import threading
import time
from typing import Any, Iterable, Iterator
import uuid

import duckdb
import pg8000.dbapi
from sqlalchemy.engine import make_url

from ..operational_store import _ConnectionAdapter
from .models import AdapterResult, Assertion, Entity, EvidenceRef, Generation, Review

_logger = logging.getLogger(__name__)

SCHEMA_NAME = "knowledge"
MIGRATION_VERSION = "2026-09-21-knowledge-v3"
_DEFAULT_POOL_SIZE = 4


class KnowledgePoolTimeout(RuntimeError):
    """No pooled knowledge connection became available in time."""


_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version VARCHAR PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS kg_entity (
    tenant_id VARCHAR NOT NULL,
    entity_id VARCHAR NOT NULL,
    entity_type VARCHAR NOT NULL,
    display_name VARCHAR NOT NULL,
    canonical_id VARCHAR NOT NULL,
    normalized_id VARCHAR NOT NULL,
    provider VARCHAR NOT NULL,
    subscription_id VARCHAR NOT NULL DEFAULT '',
    resource_group VARCHAR NOT NULL DEFAULT '',
    region VARCHAR NOT NULL DEFAULT '',
    status VARCHAR NOT NULL DEFAULT 'active',
    properties_json TEXT NOT NULL DEFAULT '{}',
    first_seen_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (tenant_id, entity_id)
);
CREATE INDEX IF NOT EXISTS kg_entity_normalized ON kg_entity (tenant_id, provider, normalized_id);
CREATE INDEX IF NOT EXISTS kg_entity_type ON kg_entity (tenant_id, entity_type);

CREATE TABLE IF NOT EXISTS kg_entity_alias (
    tenant_id VARCHAR NOT NULL,
    provider VARCHAR NOT NULL,
    normalized_external_id VARCHAR NOT NULL,
    incarnation INTEGER NOT NULL DEFAULT 1,
    entity_id VARCHAR NOT NULL,
    valid_from TIMESTAMPTZ NOT NULL,
    valid_to TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, provider, normalized_external_id, incarnation)
);

CREATE TABLE IF NOT EXISTS kg_evidence_ref (
    tenant_id VARCHAR NOT NULL,
    evidence_id VARCHAR NOT NULL,
    source_system VARCHAR NOT NULL,
    locator VARCHAR NOT NULL,
    source_version VARCHAR NOT NULL DEFAULT '',
    captured_at TIMESTAMPTZ,
    checksum VARCHAR NOT NULL DEFAULT '',
    status VARCHAR NOT NULL DEFAULT 'retained',
    summary_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (tenant_id, evidence_id)
);

CREATE TABLE IF NOT EXISTS kg_assertion_version (
    tenant_id VARCHAR NOT NULL,
    assertion_id VARCHAR NOT NULL,
    version INTEGER NOT NULL,
    subject_id VARCHAR NOT NULL,
    predicate VARCHAR NOT NULL,
    object_id VARCHAR NOT NULL DEFAULT '',
    value VARCHAR NOT NULL DEFAULT '',
    source_system VARCHAR NOT NULL,
    source_record VARCHAR NOT NULL DEFAULT '',
    source_version VARCHAR NOT NULL DEFAULT '',
    source_timestamp TIMESTAMPTZ,
    first_observed_at TIMESTAMPTZ NOT NULL,
    last_observed_at TIMESTAMPTZ NOT NULL,
    valid_from TIMESTAMPTZ,
    valid_to TIMESTAMPTZ,
    recorded_from TIMESTAMPTZ NOT NULL,
    recorded_to TIMESTAMPTZ,
    assertion_kind VARCHAR NOT NULL,
    method_version VARCHAR NOT NULL DEFAULT '',
    confidence_level VARCHAR NOT NULL,
    confidence_reasons_json TEXT NOT NULL DEFAULT '[]',
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    asserted_by VARCHAR NOT NULL DEFAULT 'flux',
    review_status VARCHAR NOT NULL DEFAULT 'unreviewed',
    supersedes_id VARCHAR NOT NULL DEFAULT '',
    content_hash VARCHAR NOT NULL,
    PRIMARY KEY (tenant_id, assertion_id, version)
);
CREATE INDEX IF NOT EXISTS kg_assertion_out ON kg_assertion_version (tenant_id, subject_id, predicate);
CREATE INDEX IF NOT EXISTS kg_assertion_in ON kg_assertion_version (tenant_id, object_id, predicate);
CREATE INDEX IF NOT EXISTS kg_assertion_source ON kg_assertion_version (tenant_id, source_system, recorded_to);

CREATE TABLE IF NOT EXISTS kg_generation (
    tenant_id VARCHAR NOT NULL,
    generation_id VARCHAR NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    state VARCHAR NOT NULL,
    publication_id VARCHAR NOT NULL DEFAULT '',
    manifest_json TEXT NOT NULL DEFAULT '{}',
    entity_count INTEGER NOT NULL DEFAULT 0,
    assertion_count INTEGER NOT NULL DEFAULT 0,
    error VARCHAR NOT NULL DEFAULT '',
    PRIMARY KEY (tenant_id, generation_id)
);

CREATE TABLE IF NOT EXISTS kg_active_generation (
    tenant_id VARCHAR PRIMARY KEY,
    generation_id VARCHAR NOT NULL,
    switched_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS kg_outbox (
    tenant_id VARCHAR NOT NULL,
    event_id VARCHAR NOT NULL,
    kind VARCHAR NOT NULL,
    dedupe_key VARCHAR NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL,
    processed_at TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, event_id)
);
CREATE INDEX IF NOT EXISTS kg_outbox_pending ON kg_outbox (tenant_id, processed_at);

CREATE TABLE IF NOT EXISTS kg_review (
    tenant_id VARCHAR NOT NULL,
    review_id VARCHAR NOT NULL,
    subject_id VARCHAR NOT NULL,
    assertion_id VARCHAR NOT NULL DEFAULT '',
    dimension VARCHAR NOT NULL DEFAULT '',
    proposed_value VARCHAR NOT NULL DEFAULT '',
    decision VARCHAR NOT NULL,
    rationale VARCHAR NOT NULL DEFAULT '',
    actor VARCHAR NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    expected_version INTEGER NOT NULL DEFAULT 0,
    applied VARCHAR NOT NULL DEFAULT '',
    expires_at TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, review_id)
);
CREATE INDEX IF NOT EXISTS kg_review_subject ON kg_review (tenant_id, subject_id, created_at);

CREATE TABLE IF NOT EXISTS kg_saved_view (
    tenant_id VARCHAR NOT NULL,
    view_id VARCHAR NOT NULL,
    owner VARCHAR NOT NULL,
    name VARCHAR NOT NULL,
    spec_json TEXT NOT NULL,
    notes VARCHAR NOT NULL DEFAULT '',
    shared BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (tenant_id, view_id)
);
CREATE INDEX IF NOT EXISTS kg_saved_view_owner ON kg_saved_view (tenant_id, owner, updated_at);

CREATE TABLE IF NOT EXISTS kg_reconciliation (
    tenant_id VARCHAR NOT NULL,
    run_id VARCHAR NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    generation_id VARCHAR NOT NULL DEFAULT '',
    report_json TEXT NOT NULL DEFAULT '{}',
    healthy BOOLEAN NOT NULL,
    PRIMARY KEY (tenant_id, run_id)
);
"""

# PostgreSQL-only hardening (spec §4, §13), each group tolerated on failure so
# an Azure server without the extension allow-listed still initializes.
# Every group runs in its own transaction under the schema-init advisory lock
# and only creates what is missing: the previous version dropped and rebuilt
# the exclusion constraint on every process start (an exclusive lock and a
# full gist build), and a failure in one statement skipped all later ones.
_PG_INDEXES = {
    # No two active versions of one assertion (belt and braces over apply()).
    "unique_active": "CREATE UNIQUE INDEX IF NOT EXISTS kg_assertion_one_active ON kg_assertion_version (tenant_id, assertion_id) WHERE recorded_to IS NULL",
    # One host pool per VM: at most one active MEMBER_OF per subject.
    "member_of_single": "CREATE UNIQUE INDEX IF NOT EXISTS kg_member_of_single ON kg_assertion_version (tenant_id, subject_id) WHERE predicate = 'MEMBER_OF' AND recorded_to IS NULL",
}
# Row policies as defense in depth: a session that sets flux.tenant_id sees
# only that tenant. The table owner bypasses RLS unless FORCE is set, so the
# application role should not own the tables in production. Drop and create
# share one transaction so no reader ever sees a table with RLS on and no
# policy.
_PG_POLICIES = {
    table: [
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
        f"DROP POLICY IF EXISTS {policy} ON {table}",
        f"CREATE POLICY {policy} ON {table} "
        "USING (current_setting('flux.tenant_id', true) IS NULL OR current_setting('flux.tenant_id', true) = '' "
        "OR tenant_id = current_setting('flux.tenant_id', true))",
    ]
    for table, policy in (
        ("kg_entity", "kg_entity_tenant"), ("kg_assertion_version", "kg_assertion_tenant"),
        ("kg_evidence_ref", "kg_evidence_tenant"), ("kg_review", "kg_review_tenant"),
    )
}
# Temporal exclusion needs btree_gist. Where the extension cannot be created,
# the unique-active index plus the apply logic carry the invariant, and
# status() says which.
_PG_EXCLUSION_NAME = "kg_assertion_no_overlap"
_PG_EXCLUSION = (
    "ALTER TABLE kg_assertion_version ADD CONSTRAINT kg_assertion_no_overlap EXCLUDE USING gist ("
    "tenant_id WITH =, assertion_id WITH =, tstzrange(recorded_from, recorded_to, '[)') WITH &&)"
)
_SCHEMA_LOCK = "SELECT pg_advisory_xact_lock(hashtext('flux-knowledge-schema-init'))"
_APPLY_LOCK = "SELECT pg_advisory_xact_lock(hashtext(?))"



def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: Any) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


_GUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def _weak_name(entity: Entity) -> bool:
    """A display name that only repeats an identifier (the subscription GUID,
    the ARM id) and should not replace a friendly one."""
    name = (entity.display_name or "").strip()
    return not name or bool(_GUID.match(name)) or name.lower() in {
        (entity.normalized_id or "").lower(), (entity.canonical_id or "").lower(),
    }


def _merge_entities(groups: Iterable[Iterable[Entity]]) -> list[Entity]:
    """One record per entity across all adapters of a run.

    Adapters see the same resource with different detail: the SQL adapter
    knows a subscription's friendly name and a VM's region and SKU, the AVD
    and recommendation adapters often only its id. Last-writer-wins upserts
    replaced the good values with blanks; here non-empty values win, a
    friendly name beats an id-shaped one, and properties are merged.
    """
    merged: dict[str, Entity] = {}
    for group in groups:
        for entity in group:
            current = merged.get(entity.entity_id)
            if current is None:
                merged[entity.entity_id] = entity
                continue
            name = current.display_name
            if _weak_name(current) and not _weak_name(entity):
                name = entity.display_name
            elif not name:
                name = entity.display_name
            merged[entity.entity_id] = dataclasses.replace(
                current,
                entity_type=current.entity_type or entity.entity_type,
                display_name=name,
                canonical_id=current.canonical_id or entity.canonical_id,
                subscription_id=current.subscription_id or entity.subscription_id,
                resource_group=current.resource_group or entity.resource_group,
                region=current.region or entity.region,
                properties={**entity.properties, **{k: v for k, v in current.properties.items() if v not in (None, "")}},
            )
    return list(merged.values())


def content_hash(assertion: Assertion) -> str:
    return hashlib.sha256(assertion.content_hash_input().encode("utf-8")).hexdigest()[:32]


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _loads(value: Any, default: Any) -> Any:
    if value in (None, ""):
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _ts(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


class KnowledgeStore:
    """Connection management and the write/read primitives for the knowledge schema."""

    def __init__(self, *, database_url: str = "", duckdb_path: Path, pool_size: int | None = None) -> None:
        self.database_url = database_url.strip()
        self.duckdb_path = Path(duckdb_path)
        # The DuckDB file is the dev fallback only. On App Service wwwroot is
        # read-only (run-from-package), and the first production materialize
        # failed on this mkdir although PostgreSQL was configured.
        if not self.database_url:
            self.duckdb_path.parent.mkdir(parents=True, exist_ok=True)
        size = pool_size if pool_size is not None else int(os.getenv("FLUX_KNOWLEDGE_POOL_SIZE", str(_DEFAULT_POOL_SIZE)))
        self._pool_size = max(1, size)
        self._capacity = threading.BoundedSemaphore(self._pool_size)
        self._acquire_timeout = float(os.getenv("FLUX_KNOWLEDGE_POOL_TIMEOUT_SECONDS", "10"))
        self._idle: queue.LifoQueue[Any] = queue.LifoQueue(maxsize=self._pool_size)
        self._duckdb_lock = threading.RLock()
        self._closed = False

    @property
    def backend(self) -> str:
        return "postgres" if self.database_url else "duckdb"

    # --- connections ----------------------------------------------------------

    def _new_connection(self) -> Any:
        url = make_url(self.database_url)
        ssl_mode = str(url.query.get("sslmode", "require")).lower()
        ssl_context: ssl.SSLContext | bool = False if ssl_mode == "disable" else ssl.create_default_context()
        connection = pg8000.dbapi.connect(
            user=url.username or "",
            password=url.password or "",
            host=url.host or "127.0.0.1",
            port=url.port or 5432,
            database=url.database or "",
            ssl_context=ssl_context,
            timeout=30,
            application_name="flux-knowledge",
        )
        cursor = connection.cursor()
        cursor.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA_NAME}")
        cursor.execute(f"SET search_path TO {SCHEMA_NAME}, public")
        cursor.close()
        connection.commit()
        return connection

    def _acquire(self) -> Any:
        if not self._capacity.acquire(timeout=self._acquire_timeout):
            raise KnowledgePoolTimeout(f"knowledge pool exhausted after {self._acquire_timeout:.0f}s")
        try:
            try:
                connection = self._idle.get_nowait()
            except queue.Empty:
                return self._new_connection()
            try:
                cursor = connection.cursor()
                cursor.execute("SELECT 1")
                cursor.close()
                connection.rollback()
                return connection
            except Exception:  # noqa: BLE001 - dead idle socket; replace it
                try:
                    connection.close()
                except Exception:  # noqa: BLE001
                    pass
                return self._new_connection()
        except BaseException:
            self._capacity.release()
            raise

    def _release(self, connection: Any, healthy: bool) -> None:
        try:
            if healthy and not self._closed:
                try:
                    self._idle.put_nowait(connection)
                    return
                except queue.Full:
                    pass
            try:
                connection.close()
            except Exception:  # noqa: BLE001
                pass
        finally:
            self._capacity.release()

    @contextmanager
    def connect(self, read_only: bool = False) -> Iterator[_ConnectionAdapter]:
        if self.backend == "duckdb":
            with self._duckdb_lock:
                connection = duckdb.connect(str(self.duckdb_path), read_only=False)
                try:
                    # DuckDB's Python connection autocommits each statement;
                    # without an explicit transaction a failure part-way
                    # through apply() left a "building" generation and closed
                    # versions with no successor.
                    connection.begin()
                    try:
                        yield _ConnectionAdapter(connection=connection, backend="duckdb", read_only=read_only)
                        connection.commit()
                    except BaseException:
                        connection.rollback()
                        raise
                finally:
                    connection.close()
            return
        connection = self._acquire()
        healthy = True
        try:
            adapter = _ConnectionAdapter(connection=connection, backend="postgres", read_only=read_only)
            try:
                yield adapter
                connection.commit()
            except BaseException:
                try:
                    connection.rollback()
                except Exception:  # noqa: BLE001
                    healthy = False
                raise
        except (pg8000.dbapi.InterfaceError, OSError):
            healthy = False
            raise
        finally:
            self._release(connection, healthy)

    def close(self) -> None:
        self._closed = True
        while True:
            try:
                connection = self._idle.get_nowait()
            except queue.Empty:
                break
            try:
                connection.close()
            except Exception:  # noqa: BLE001
                pass

    # --- schema ---------------------------------------------------------------

    def init(self) -> None:
        with self.connect() as db:
            if db.backend == "postgres":
                db.execute("SELECT pg_advisory_xact_lock(hashtext('flux-knowledge-schema-init'))")
            for statement in _DDL.split(";"):
                text = statement.strip()
                if text:
                    db.execute(text)
            db.execute("SELECT 1 FROM schema_migrations WHERE version = ?", [MIGRATION_VERSION])
            if db.fetchone() is None:
                db.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", [MIGRATION_VERSION, _now()])
        if self.backend == "postgres":
            self.hardening = self._apply_hardening()

    hardening: dict[str, bool] = {}

    def _apply_hardening(self) -> dict[str, bool]:
        """Each hardening unit in its own locked transaction, so one refusal
        (no extension allowlist, no policy privilege, existing rows that break
        an index) neither undoes nor skips the others."""
        outcome: dict[str, bool] = {}

        def run(label: str, statements: list[str]) -> bool:
            try:
                with self.connect() as db:
                    db.execute(_SCHEMA_LOCK)
                    for statement in statements:
                        db.execute(statement)
                return True
            except Exception as error:  # noqa: BLE001 - hardening is best effort, disclosed in status
                _logger.warning("knowledge hardening skipped (%s): %s", label, str(error)[:200])
                return False

        indexes = [run(name, [statement]) for name, statement in _PG_INDEXES.items()]
        policies = [run(f"policy {table}", statements) for table, statements in _PG_POLICIES.items()]
        outcome["policies"] = all(indexes) and all(policies)
        outcome["exclusion"] = self._ensure_exclusion()
        return outcome

    def _ensure_exclusion(self) -> bool:
        try:
            with self.connect() as db:
                db.execute(_SCHEMA_LOCK)
                db.execute(
                    "SELECT 1 FROM pg_constraint WHERE conname = ? AND conrelid = 'kg_assertion_version'::regclass",
                    [_PG_EXCLUSION_NAME],
                )
                if db.fetchone() is not None:
                    return True
                db.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
                db.execute(_PG_EXCLUSION)
            return True
        except Exception as error:  # noqa: BLE001 - disclosed in status
            _logger.warning("knowledge hardening skipped (exclusion): %s", str(error)[:200])
            return False

    def set_tenant_context(self, db: _ConnectionAdapter, tenant_id: str) -> None:
        """Bind the row policies to one tenant for the rest of this transaction."""
        if db.backend == "postgres":
            db.execute("SELECT set_config('flux.tenant_id', ?, true)", [tenant_id])

    # --- writes ---------------------------------------------------------------

    def apply(self, tenant_id: str, results: Iterable[AdapterResult], *, publication_id: str) -> Generation:
        """Stage one materialization run and switch the active generation.

        One transaction: entities and evidence are upserted, assertions are
        versioned on change (identical content only refreshes last-observed),
        assertions from a *complete* adapter that were not seen again are
        closed, and the generation pointer moves last. A failure leaves the
        previous generation active.
        """
        results = list(results)
        generation_id = str(uuid.uuid4())
        manifest: dict[str, Any] = {
            "publicationId": publication_id,
            "adapters": [result.summary() for result in results],
        }
        entity_count = 0
        assertion_count = 0
        entities = _merge_entities(result.entities for result in results)
        with self.connect() as db:
            # One apply per tenant at a time: the materialize job and an admin
            # prerequisite could otherwise interleave, and the loser hit a
            # primary-key violation or re-closed a version with a later time
            # (which breaks the recorded-interval exclusion constraint).
            if db.backend == "postgres":
                db.execute(_APPLY_LOCK, [f"kg-apply:{tenant_id}"])
            self.set_tenant_context(db, tenant_id)
            db.execute("SELECT generation_id FROM kg_active_generation WHERE tenant_id = ?", [tenant_id])
            row = db.fetchone()
            manifest["previousGeneration"] = str(row[0]) if row else None
            # Recorded time must advance between generations even inside one
            # clock tick (Windows resolves to ~15 ms), or a replay at the
            # boundary cannot tell the two apart. Read under the lock.
            now = _now()
            db.execute("SELECT max(created_at) FROM kg_generation WHERE tenant_id = ?", [tenant_id])
            row = db.fetchone()
            latest = _as_utc(row[0]) if row and row[0] is not None else None
            if latest is not None and latest >= now:
                now = latest + timedelta(microseconds=1)
            db.execute(
                "INSERT INTO kg_generation (tenant_id, generation_id, created_at, state, publication_id, manifest_json) VALUES (?, ?, ?, ?, ?, ?)",
                [tenant_id, generation_id, now, "building", publication_id, _json(manifest)],
            )
            entity_count += self._upsert_entities(db, tenant_id, entities, now)
            for result in results:
                self._upsert_evidence(db, tenant_id, result.evidence)
                assertion_count += self._apply_assertions(db, tenant_id, result, now)
            db.execute(
                "INSERT INTO kg_outbox (tenant_id, event_id, kind, dedupe_key, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                [tenant_id, str(uuid.uuid4()), "generation_activated", generation_id, _json({"generationId": generation_id, "publicationId": publication_id}), now],
            )
            db.execute(
                "UPDATE kg_generation SET state = ?, entity_count = ?, assertion_count = ? WHERE tenant_id = ? AND generation_id = ?",
                ["active", entity_count, assertion_count, tenant_id, generation_id],
            )
            db.execute(
                "UPDATE kg_generation SET state = ? WHERE tenant_id = ? AND state = ? AND generation_id <> ?",
                ["superseded", tenant_id, "active", generation_id],
            )
            db.execute("DELETE FROM kg_active_generation WHERE tenant_id = ?", [tenant_id])
            db.execute(
                "INSERT INTO kg_active_generation (tenant_id, generation_id, switched_at) VALUES (?, ?, ?)",
                [tenant_id, generation_id, now],
            )
        if self.backend == "postgres" and assertion_count >= 1000:
            try:
                with self.connect() as db:
                    db.execute("ANALYZE kg_assertion_version")
                    db.execute("ANALYZE kg_entity")
            except Exception as error:  # noqa: BLE001 - statistics are a nicety
                _logger.warning("knowledge: ANALYZE after apply failed: %s", error)
        return Generation(
            tenant_id=tenant_id, generation_id=generation_id, created_at=now, state="active",
            publication_id=publication_id, manifest=manifest, entity_count=entity_count, assertion_count=assertion_count,
        )

    def _upsert_entities(self, db: _ConnectionAdapter, tenant_id: str, entities: Iterable[Entity], now: datetime) -> int:
        count = 0
        for entity in entities:
            db.execute(
                """
                INSERT INTO kg_entity (tenant_id, entity_id, entity_type, display_name, canonical_id, normalized_id, provider,
                                       subscription_id, resource_group, region, status, properties_json, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (tenant_id, entity_id) DO UPDATE SET
                    entity_type = COALESCE(NULLIF(excluded.entity_type, ''), kg_entity.entity_type),
                    display_name = COALESCE(NULLIF(excluded.display_name, ''), kg_entity.display_name),
                    canonical_id = COALESCE(NULLIF(excluded.canonical_id, ''), kg_entity.canonical_id),
                    subscription_id = COALESCE(NULLIF(excluded.subscription_id, ''), kg_entity.subscription_id),
                    resource_group = COALESCE(NULLIF(excluded.resource_group, ''), kg_entity.resource_group),
                    region = COALESCE(NULLIF(excluded.region, ''), kg_entity.region),
                    status = COALESCE(NULLIF(excluded.status, ''), kg_entity.status),
                    properties_json = CASE WHEN excluded.properties_json IN ('', '{}') THEN kg_entity.properties_json
                                           ELSE excluded.properties_json END,
                    last_seen_at = excluded.last_seen_at
                """,
                [
                    tenant_id, entity.entity_id, entity.entity_type, entity.display_name, entity.canonical_id,
                    entity.normalized_id, entity.provider, entity.subscription_id, entity.resource_group, entity.region,
                    entity.status, _json(entity.properties), now, now,
                ],
            )
            db.execute(
                """
                INSERT INTO kg_entity_alias (tenant_id, provider, normalized_external_id, incarnation, entity_id, valid_from)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT (tenant_id, provider, normalized_external_id, incarnation) DO NOTHING
                """,
                [tenant_id, entity.provider, entity.normalized_id, entity.entity_id, now],
            )
            count += 1
        return count

    def _upsert_evidence(self, db: _ConnectionAdapter, tenant_id: str, evidence: Iterable[EvidenceRef]) -> None:
        for item in evidence:
            db.execute(
                """
                INSERT INTO kg_evidence_ref (tenant_id, evidence_id, source_system, locator, source_version, captured_at, checksum, status, summary_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (tenant_id, evidence_id) DO UPDATE SET
                    locator = excluded.locator, source_version = excluded.source_version, captured_at = excluded.captured_at,
                    checksum = excluded.checksum, status = excluded.status, summary_json = excluded.summary_json
                """,
                [
                    tenant_id, item.evidence_id, item.source_system, item.locator, item.source_version,
                    item.captured_at, item.checksum, item.status, _json(item.summary),
                ],
            )

    def _apply_assertions(self, db: _ConnectionAdapter, tenant_id: str, result: AdapterResult, now: datetime) -> int:
        systems = sorted(result.authoritative_systems())
        active: dict[str, tuple[int, str]] = {}
        # Highest version ever written per assertion, open or closed. A claim
        # that was closed (an Advisor recommendation that went away) and is
        # observed again continues its history at max+1; restarting at 1 hit
        # the primary key and failed the whole generation (prod, 2026-09-23).
        latest_version: dict[str, int] = {}
        for system in systems:
            db.execute(
                "SELECT assertion_id, version, content_hash FROM kg_assertion_version WHERE tenant_id = ? AND source_system = ? AND recorded_to IS NULL",
                [tenant_id, system],
            )
            for assertion_id, version, digest in db.fetchall():
                active[assertion_id] = (int(version), str(digest))
            db.execute(
                "SELECT assertion_id, max(version) FROM kg_assertion_version WHERE tenant_id = ? AND source_system = ? GROUP BY assertion_id",
                [tenant_id, system],
            )
            for assertion_id, version in db.fetchall():
                latest_version[assertion_id] = int(version)
        seen: set[str] = set()
        applied = 0
        for assertion in result.assertions:
            if assertion.assertion_id in seen:
                # The same claim twice in one run is one claim.
                continue
            digest = content_hash(assertion)
            seen.add(assertion.assertion_id)
            current = active.get(assertion.assertion_id)
            if current and current[1] == digest:
                db.execute(
                    "UPDATE kg_assertion_version SET last_observed_at = ?, source_version = ? WHERE tenant_id = ? AND assertion_id = ? AND version = ?",
                    [now, assertion.source_version, tenant_id, assertion.assertion_id, current[0]],
                )
                applied += 1
                continue
            previous_version = latest_version.get(assertion.assertion_id, 0)
            version = previous_version + 1
            supersedes = assertion.assertion_id if previous_version else ""
            if current:
                db.execute(
                    "UPDATE kg_assertion_version SET recorded_to = ?, valid_to = COALESCE(valid_to, ?) "
                    "WHERE tenant_id = ? AND assertion_id = ? AND version = ? AND recorded_to IS NULL",
                    [now, now, tenant_id, assertion.assertion_id, current[0]],
                )
            if assertion.predicate == "MEMBER_OF":
                # Single-valued: a VM that moved pool supersedes its previous
                # membership. The old row must close before the insert, or
                # the one-active-MEMBER_OF index rejects the whole apply.
                # Two memberships claimed by the same run are a contradiction,
                # not a move: those stay open, so PostgreSQL refuses the apply
                # and reconciliation flags it (a VM is in one host pool).
                db.execute(
                    "SELECT assertion_id, version FROM kg_assertion_version WHERE tenant_id = ? AND subject_id = ? "
                    "AND predicate = 'MEMBER_OF' AND assertion_id <> ? AND recorded_to IS NULL",
                    [tenant_id, assertion.subject_id, assertion.assertion_id],
                )
                for other_id, other_version in db.fetchall():
                    if str(other_id) in seen:
                        continue
                    db.execute(
                        "UPDATE kg_assertion_version SET recorded_to = ?, valid_to = COALESCE(valid_to, ?) "
                        "WHERE tenant_id = ? AND assertion_id = ? AND version = ? AND recorded_to IS NULL",
                        [now, now, tenant_id, other_id, other_version],
                    )
                    active.pop(str(other_id), None)
            latest_version[assertion.assertion_id] = version
            active[assertion.assertion_id] = (version, digest)
            db.execute(
                """
                INSERT INTO kg_assertion_version (
                    tenant_id, assertion_id, version, subject_id, predicate, object_id, value, source_system, source_record,
                    source_version, source_timestamp, first_observed_at, last_observed_at, valid_from, valid_to, recorded_from,
                    recorded_to, assertion_kind, method_version, confidence_level, confidence_reasons_json, evidence_refs_json,
                    asserted_by, review_status, supersedes_id, content_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    tenant_id, assertion.assertion_id, version, assertion.subject_id, assertion.predicate, assertion.object_id,
                    assertion.value, assertion.source_system, assertion.source_record, assertion.source_version,
                    assertion.source_timestamp, now, now, assertion.valid_from or assertion.source_timestamp or now,
                    assertion.valid_to, now, assertion.assertion_kind, assertion.method_version, assertion.confidence_level,
                    _json(assertion.confidence_reasons), _json(assertion.evidence_refs), assertion.asserted_by,
                    assertion.review_status, supersedes, digest,
                ],
            )
            applied += 1
        if result.complete:
            # Deletion needs a complete run for the adapter's scope (spec §7).
            # Missing from a partial run means unknown, not gone. When the run
            # covered only some subscriptions, only subjects inside them may
            # be closed: one scope's collector failure keeps its edges.
            unseen = [assertion_id for assertion_id in active if assertion_id not in seen]
            if unseen and result.covered_subscriptions is not None:
                covered = sorted(item.lower() for item in result.covered_subscriptions)
                allowed: set[str] = set()
                if covered:
                    for start in range(0, len(unseen), 500):
                        chunk = unseen[start:start + 500]
                        db.execute(
                            f"""
                            SELECT a.assertion_id FROM kg_assertion_version a
                            JOIN kg_entity s ON s.tenant_id = a.tenant_id AND s.entity_id = a.subject_id
                            WHERE a.tenant_id = ? AND a.recorded_to IS NULL
                              AND a.assertion_id IN ({", ".join("?" for _ in chunk)})
                              AND lower(s.subscription_id) IN ({", ".join("?" for _ in covered)})
                            """,
                            [tenant_id, *chunk, *covered],
                        )
                        allowed.update(str(row[0]) for row in db.fetchall())
                unseen = [assertion_id for assertion_id in unseen if assertion_id in allowed]
            for assertion_id in unseen:
                version = active[assertion_id][0]
                db.execute(
                    "UPDATE kg_assertion_version SET recorded_to = ?, valid_to = COALESCE(valid_to, ?) "
                    "WHERE tenant_id = ? AND assertion_id = ? AND version = ? AND recorded_to IS NULL",
                    [now, now, tenant_id, assertion_id, version],
                )
        return applied

    # --- reads ----------------------------------------------------------------

    _ENTITY_COLUMNS = (
        "tenant_id, entity_id, entity_type, display_name, canonical_id, normalized_id, provider, "
        "subscription_id, resource_group, region, status, properties_json"
    )

    @staticmethod
    def _entity(row: tuple[Any, ...]) -> Entity:
        return Entity(
            tenant_id=row[0], entity_id=row[1], entity_type=row[2], display_name=row[3], canonical_id=row[4],
            normalized_id=row[5], provider=row[6], subscription_id=row[7], resource_group=row[8], region=row[9],
            status=row[10], properties=_loads(row[11], {}),
        )

    def get_entity(self, tenant_id: str, entity_id: str) -> Entity | None:
        with self.connect(read_only=True) as db:
            db.execute(f"SELECT {self._ENTITY_COLUMNS} FROM kg_entity WHERE tenant_id = ? AND entity_id = ?", [tenant_id, entity_id])
            row = db.fetchone()
        return self._entity(row) if row else None

    def get_entities(self, tenant_id: str, entity_ids: Iterable[str]) -> dict[str, Entity]:
        ids = sorted({item for item in entity_ids if item})
        if not ids:
            return {}
        result: dict[str, Entity] = {}
        with self.connect(read_only=True) as db:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                placeholders = ", ".join("?" for _ in chunk)
                db.execute(
                    f"SELECT {self._ENTITY_COLUMNS} FROM kg_entity WHERE tenant_id = ? AND entity_id IN ({placeholders})",
                    [tenant_id, *chunk],
                )
                for row in db.fetchall():
                    entity = self._entity(row)
                    result[entity.entity_id] = entity
        return result

    def resolve_alias(self, tenant_id: str, provider: str, normalized_external_id: str) -> str:
        with self.connect(read_only=True) as db:
            db.execute(
                "SELECT entity_id FROM kg_entity_alias WHERE tenant_id = ? AND provider = ? AND normalized_external_id = ? AND valid_to IS NULL ORDER BY incarnation DESC",
                [tenant_id, provider, normalized_external_id],
            )
            row = db.fetchone()
        return str(row[0]) if row else ""

    def search_entities(self, tenant_id: str, text: str, *, entity_type: str = "", limit: int = 25) -> list[Entity]:
        pattern = f"%{text.strip().lower()}%"
        where = ["tenant_id = ?", "(lower(display_name) LIKE ? OR normalized_id LIKE ?)"]
        params: list[Any] = [tenant_id, pattern, pattern]
        if entity_type:
            where.append("entity_type = ?")
            params.append(entity_type)
        params.append(max(1, min(limit, 200)))
        with self.connect(read_only=True) as db:
            db.execute(
                f"SELECT {self._ENTITY_COLUMNS} FROM kg_entity WHERE {' AND '.join(where)} ORDER BY display_name, entity_id LIMIT ?",
                params,
            )
            return [self._entity(row) for row in db.fetchall()]

    _ASSERTION_COLUMNS = (
        "tenant_id, assertion_id, version, subject_id, predicate, object_id, value, source_system, source_record, "
        "source_version, source_timestamp, first_observed_at, last_observed_at, valid_from, valid_to, recorded_from, "
        "recorded_to, assertion_kind, method_version, confidence_level, confidence_reasons_json, evidence_refs_json, "
        "asserted_by, review_status, supersedes_id"
    )

    @staticmethod
    def _assertion(row: tuple[Any, ...]) -> Assertion:
        return Assertion(
            tenant_id=row[0], assertion_id=row[1], version=int(row[2]), subject_id=row[3], predicate=row[4],
            object_id=row[5] or "", value=row[6] or "", source_system=row[7], source_record=row[8] or "",
            source_version=row[9] or "", source_timestamp=_ts(row[10]), first_observed_at=_ts(row[11]),
            last_observed_at=_ts(row[12]), valid_from=_ts(row[13]), valid_to=_ts(row[14]), recorded_from=_ts(row[15]),
            recorded_to=_ts(row[16]), assertion_kind=row[17], method_version=row[18] or "", confidence_level=row[19],
            confidence_reasons=_loads(row[20], []), evidence_refs=_loads(row[21], []), asserted_by=row[22] or "flux",
            review_status=row[23], supersedes_id=row[24] or "",
        )

    def neighbors(
        self,
        tenant_id: str,
        entity_id: str,
        *,
        predicates: Iterable[str] = (),
        direction: str = "both",
        limit: int = 100,
        offset: int = 0,
        known_at: datetime | None = None,
        as_of: datetime | None = None,
    ) -> tuple[list[Assertion], int]:
        """Assertions touching ``entity_id``; (page, total).

        ``known_at`` selects the versions Flux had recorded at that instant
        (transaction time); ``as_of`` selects claims valid in the world at
        that instant. Both default to now.
        """
        wanted = sorted({item for item in predicates if item})
        columns = ["subject_id"] if direction == "out" else ["object_id"] if direction == "in" else ["subject_id", "object_id"]
        if direction not in ("in", "out", "both"):
            return [], 0
        temporal, temporal_params = self._temporal_where(known_at, as_of)
        predicate_where = f" AND predicate IN ({', '.join('?' for _ in wanted)})" if wanted else ""
        # One SELECT per direction, unioned: an OR across subject_id and
        # object_id defeats both adjacency indexes and scans the table.
        # A self-loop (subject == object) appears once; UNION deduplicates.
        parts = []
        params: list[Any] = []
        for column in columns:
            parts.append(f"SELECT {self._ASSERTION_COLUMNS} FROM kg_assertion_version WHERE tenant_id = ? AND {column} = ?{temporal}{predicate_where}")
            params.extend([tenant_id, entity_id, *temporal_params, *wanted])
        union = " UNION ".join(parts)
        with self.connect(read_only=True) as db:
            db.execute(f"SELECT count(*) FROM ({union}) AS edges", params)
            total = int(db.fetchone()[0])
            db.execute(
                f"SELECT * FROM ({union}) AS edges ORDER BY predicate, subject_id, object_id, assertion_id LIMIT ? OFFSET ?",
                [*params, max(1, min(limit, 300)), max(0, offset)],
            )
            rows = db.fetchall()
        return [self._assertion(row) for row in rows], total

    @staticmethod
    def _temporal_where(known_at: datetime | None, as_of: datetime | None) -> tuple[str, list[Any]]:
        where = ""
        params: list[Any] = []
        if known_at is None:
            where += " AND recorded_to IS NULL"
        else:
            where += " AND recorded_from <= ? AND (recorded_to IS NULL OR recorded_to > ?)"
            params.extend([known_at, known_at])
        if as_of is not None:
            where += " AND (valid_from IS NULL OR valid_from <= ?) AND (valid_to IS NULL OR valid_to > ?)"
            params.extend([as_of, as_of])
        return where, params

    def assertion_versions(self, tenant_id: str, assertion_id: str) -> list[Assertion]:
        with self.connect(read_only=True) as db:
            db.execute(
                f"SELECT {self._ASSERTION_COLUMNS} FROM kg_assertion_version WHERE tenant_id = ? AND assertion_id = ? ORDER BY version DESC",
                [tenant_id, assertion_id],
            )
            return [self._assertion(row) for row in db.fetchall()]

    def get_evidence(self, tenant_id: str, evidence_ids: Iterable[str]) -> dict[str, EvidenceRef]:
        ids = sorted({item for item in evidence_ids if item})
        if not ids:
            return {}
        placeholders = ", ".join("?" for _ in ids)
        with self.connect(read_only=True) as db:
            db.execute(
                f"SELECT tenant_id, evidence_id, source_system, locator, source_version, captured_at, checksum, status, summary_json FROM kg_evidence_ref WHERE tenant_id = ? AND evidence_id IN ({placeholders})",
                [tenant_id, *ids],
            )
            rows = db.fetchall()
        return {
            row[1]: EvidenceRef(
                tenant_id=row[0], evidence_id=row[1], source_system=row[2], locator=row[3], source_version=row[4] or "",
                captured_at=_ts(row[5]), checksum=row[6] or "", status=row[7], summary=_loads(row[8], {}),
            )
            for row in rows
        }

    # --- bulk reads (estate map) -----------------------------------------------
    # Set-based reads for aggregates over the whole tenant: one query per call,
    # never one per entity. Read-only; the estate map is their only caller.

    _BULK_CHUNK = 5000

    def entities_by_type(self, tenant_id: str, entity_types: Iterable[str], *, with_properties: bool = True) -> list[Entity]:
        """Every entity of the given types for a tenant.

        ``with_properties=False`` skips the properties column (and its JSON
        parse) for callers that need identity and placement only."""
        types = sorted({item for item in entity_types if item})
        if not types:
            return []
        columns = self._ENTITY_COLUMNS if with_properties else self._ENTITY_COLUMNS.replace(", properties_json", ", '{}'")
        with self.connect(read_only=True) as db:
            db.execute(
                f"SELECT {columns} FROM kg_entity WHERE tenant_id = ? AND entity_type IN ({', '.join('?' for _ in types)})",
                [tenant_id, *types],
            )
            rows = db.fetchall()
        return [self._entity(row) for row in rows]

    def edge_rows(
        self, tenant_id: str, predicates: Iterable[str], *, known_at: datetime | None = None,
    ) -> list[tuple[str, str, str, str, str, list[str]]]:
        """Current assertions of the given predicates as lean tuples:
        (assertion_id, subject_id, predicate, object_id, value, evidence_refs).

        ``known_at`` selects what Flux had recorded at that instant (the
        rollback pin), as ``neighbors`` does."""
        wanted = sorted({item for item in predicates if item})
        if not wanted:
            return []
        temporal, temporal_params = self._temporal_where(known_at, None)
        with self.connect(read_only=True) as db:
            db.execute(
                "SELECT assertion_id, subject_id, predicate, object_id, value, evidence_refs_json FROM kg_assertion_version "
                f"WHERE tenant_id = ? AND predicate IN ({', '.join('?' for _ in wanted)}){temporal}",
                [tenant_id, *wanted, *temporal_params],
            )
            rows = db.fetchall()
        return [
            (str(row[0]), str(row[1]), str(row[2]), str(row[3] or ""), str(row[4] or ""), _loads(row[5], []))
            for row in rows
        ]

    def evidence_summaries(self, tenant_id: str, evidence_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        """Summary JSON per evidence id, in a few large chunks."""
        ids = sorted({item for item in evidence_ids if item})
        result: dict[str, dict[str, Any]] = {}
        if not ids:
            return result
        with self.connect(read_only=True) as db:
            for start in range(0, len(ids), self._BULK_CHUNK):
                chunk = ids[start:start + self._BULK_CHUNK]
                db.execute(
                    f"SELECT evidence_id, summary_json FROM kg_evidence_ref WHERE tenant_id = ? AND evidence_id IN ({', '.join('?' for _ in chunk)})",
                    [tenant_id, *chunk],
                )
                for evidence_id, summary in db.fetchall():
                    result[str(evidence_id)] = _loads(summary, {})
        return result

    def active_generation(self, tenant_id: str) -> Generation | None:
        with self.connect(read_only=True) as db:
            db.execute(
                """
                SELECT g.tenant_id, g.generation_id, g.created_at, g.state, g.publication_id, g.manifest_json, g.entity_count, g.assertion_count, g.error
                FROM kg_active_generation a JOIN kg_generation g ON g.tenant_id = a.tenant_id AND g.generation_id = a.generation_id
                WHERE a.tenant_id = ?
                """,
                [tenant_id],
            )
            row = db.fetchone()
        if not row:
            return None
        return Generation(
            tenant_id=row[0], generation_id=row[1], created_at=_ts(row[2]) or _now(), state=row[3], publication_id=row[4] or "",
            manifest=_loads(row[5], {}), entity_count=int(row[6] or 0), assertion_count=int(row[7] or 0), error=row[8] or "",
        )

    def counts(self, tenant_id: str) -> dict[str, int]:
        with self.connect(read_only=True) as db:
            db.execute("SELECT count(*) FROM kg_entity WHERE tenant_id = ?", [tenant_id])
            entities = int(db.fetchone()[0])
            db.execute("SELECT count(*) FROM kg_assertion_version WHERE tenant_id = ? AND recorded_to IS NULL", [tenant_id])
            active = int(db.fetchone()[0])
            db.execute("SELECT count(*) FROM kg_assertion_version WHERE tenant_id = ?", [tenant_id])
            versions = int(db.fetchone()[0])
        return {"entities": entities, "activeAssertions": active, "assertionVersions": versions}

    # --- generations ----------------------------------------------------------

    def generations(self, tenant_id: str, limit: int = 20) -> list[Generation]:
        with self.connect(read_only=True) as db:
            db.execute(
                "SELECT tenant_id, generation_id, created_at, state, publication_id, manifest_json, entity_count, assertion_count, error FROM kg_generation WHERE tenant_id = ? ORDER BY created_at DESC LIMIT ?",
                [tenant_id, max(1, min(limit, 200))],
            )
            rows = db.fetchall()
        return [
            Generation(
                tenant_id=row[0], generation_id=row[1], created_at=_ts(row[2]) or _now(), state=row[3], publication_id=row[4] or "",
                manifest=_loads(row[5], {}), entity_count=int(row[6] or 0), assertion_count=int(row[7] or 0), error=row[8] or "",
            )
            for row in rows
        ]

    def rollback(self, tenant_id: str, generation_id: str, *, actor: str) -> Generation:
        """Point the active generation at an earlier one without rewriting history.

        Reads then use ``known_at_for_active`` so the projection is exactly
        what Flux knew when that generation was the newest. Nothing is
        deleted or reopened; a later materialization moves forward again.
        """
        target = next((item for item in self.generations(tenant_id, limit=200) if item.generation_id == generation_id), None)
        if target is None:
            raise LookupError(generation_id)
        now = _now()
        with self.connect() as db:
            self.set_tenant_context(db, tenant_id)
            db.execute("DELETE FROM kg_active_generation WHERE tenant_id = ?", [tenant_id])
            db.execute("INSERT INTO kg_active_generation (tenant_id, generation_id, switched_at) VALUES (?, ?, ?)", [tenant_id, generation_id, now])
            db.execute("UPDATE kg_generation SET state = ? WHERE tenant_id = ? AND state = ?", ["superseded", tenant_id, "active"])
            db.execute("UPDATE kg_generation SET state = ? WHERE tenant_id = ? AND generation_id = ?", ["active", tenant_id, generation_id])
            db.execute(
                "INSERT INTO kg_outbox (tenant_id, event_id, kind, dedupe_key, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                [tenant_id, str(uuid.uuid4()), "generation_rolled_back", generation_id, _json({"generationId": generation_id, "actor": actor}), now],
            )
        target.state = "active"
        return target

    def known_at_for_active(self, tenant_id: str) -> datetime | None:
        """None when the active generation is the newest; otherwise the
        instant the next generation was built, which is the last moment the
        active one was the whole truth (half-open, so that instant excludes
        the newer versions)."""
        active = self.active_generation(tenant_id)
        if active is None:
            return None
        with self.connect(read_only=True) as db:
            db.execute(
                "SELECT min(created_at) FROM kg_generation WHERE tenant_id = ? AND created_at > ?",
                [tenant_id, active.created_at],
            )
            row = db.fetchone()
        if not row or row[0] is None:
            return None
        return (_ts(row[0]) or _now()) - timedelta(microseconds=1)

    # --- outbox ---------------------------------------------------------------

    def enqueue(self, tenant_id: str, kind: str, payload: dict[str, Any], *, dedupe_key: str = "") -> str:
        """Durable event; a duplicate ``dedupe_key`` for a pending event is dropped."""
        event_id = str(uuid.uuid4())
        with self.connect() as db:
            if dedupe_key:
                db.execute(
                    "SELECT 1 FROM kg_outbox WHERE tenant_id = ? AND kind = ? AND dedupe_key = ? AND processed_at IS NULL",
                    [tenant_id, kind, dedupe_key],
                )
                if db.fetchone():
                    return ""
            db.execute(
                "INSERT INTO kg_outbox (tenant_id, event_id, kind, dedupe_key, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                [tenant_id, event_id, kind, dedupe_key, _json(payload), _now()],
            )
        return event_id

    def pending_events(self, tenant_id: str, limit: int = 500) -> list[dict[str, Any]]:
        with self.connect(read_only=True) as db:
            db.execute(
                "SELECT event_id, kind, dedupe_key, payload_json, created_at FROM kg_outbox WHERE tenant_id = ? AND processed_at IS NULL ORDER BY created_at LIMIT ?",
                [tenant_id, max(1, min(limit, 5000))],
            )
            rows = db.fetchall()
        return [
            {"eventId": row[0], "kind": row[1], "dedupeKey": row[2], "payload": _loads(row[3], {}), "createdAt": (_ts(row[4]) or _now()).isoformat()}
            for row in rows
        ]

    def mark_processed(self, tenant_id: str, event_ids: Iterable[str]) -> int:
        ids = sorted({item for item in event_ids if item})
        if not ids:
            return 0
        with self.connect() as db:
            placeholders = ", ".join("?" for _ in ids)
            db.execute(
                f"UPDATE kg_outbox SET processed_at = ? WHERE tenant_id = ? AND processed_at IS NULL AND event_id IN ({placeholders})",
                [_now(), tenant_id, *ids],
            )
        return len(ids)

    # --- reviews --------------------------------------------------------------

    def add_review(self, review: Review) -> Review:
        """Record a decision and its outbox event in one transaction."""
        with self.connect() as db:
            self.set_tenant_context(db, review.tenant_id)
            db.execute(
                """
                INSERT INTO kg_review (tenant_id, review_id, subject_id, assertion_id, dimension, proposed_value, decision, rationale,
                                       actor, created_at, expected_version, applied, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    review.tenant_id, review.review_id, review.subject_id, review.assertion_id, review.dimension, review.proposed_value,
                    review.decision, review.rationale, review.actor, review.created_at, review.expected_version, review.applied, review.expires_at,
                ],
            )
            db.execute(
                "INSERT INTO kg_outbox (tenant_id, event_id, kind, dedupe_key, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                [review.tenant_id, str(uuid.uuid4()), "review_recorded", review.review_id, _json(review.as_dict()), review.created_at],
            )
        return review

    def set_review_outcome(self, tenant_id: str, review_id: str, applied: str) -> None:
        with self.connect() as db:
            db.execute("UPDATE kg_review SET applied = ? WHERE tenant_id = ? AND review_id = ?", [applied[:500], tenant_id, review_id])

    _REVIEW_COLUMNS = (
        "tenant_id, review_id, subject_id, assertion_id, dimension, proposed_value, decision, rationale, actor, created_at, "
        "expected_version, applied, expires_at"
    )

    @staticmethod
    def _review(row: tuple[Any, ...]) -> Review:
        return Review(
            tenant_id=row[0], review_id=row[1], subject_id=row[2], assertion_id=row[3] or "", dimension=row[4] or "",
            proposed_value=row[5] or "", decision=row[6], rationale=row[7] or "", actor=row[8], created_at=_ts(row[9]) or _now(),
            expected_version=int(row[10] or 0), applied=row[11] or "", expires_at=_ts(row[12]),
        )

    def reviews_for(self, tenant_id: str, subject_id: str, limit: int = 50) -> list[Review]:
        with self.connect(read_only=True) as db:
            db.execute(
                f"SELECT {self._REVIEW_COLUMNS} FROM kg_review WHERE tenant_id = ? AND subject_id = ? ORDER BY created_at DESC LIMIT ?",
                [tenant_id, subject_id, max(1, min(limit, 500))],
            )
            return [self._review(row) for row in db.fetchall()]

    def latest_review(self, tenant_id: str, subject_id: str, dimension: str) -> Review | None:
        with self.connect(read_only=True) as db:
            db.execute(
                f"SELECT {self._REVIEW_COLUMNS} FROM kg_review WHERE tenant_id = ? AND subject_id = ? AND dimension = ? ORDER BY created_at DESC LIMIT 1",
                [tenant_id, subject_id, dimension],
            )
            row = db.fetchone()
        return self._review(row) if row else None

    # --- reconciliation -------------------------------------------------------

    def record_reconciliation(self, tenant_id: str, report: dict[str, Any], *, healthy: bool, generation_id: str) -> str:
        run_id = str(uuid.uuid4())
        with self.connect() as db:
            db.execute(
                "INSERT INTO kg_reconciliation (tenant_id, run_id, created_at, generation_id, report_json, healthy) VALUES (?, ?, ?, ?, ?, ?)",
                [tenant_id, run_id, _now(), generation_id, _json(report), bool(healthy)],
            )
        return run_id

    def latest_reconciliation(self, tenant_id: str) -> dict[str, Any] | None:
        with self.connect(read_only=True) as db:
            db.execute(
                "SELECT run_id, created_at, generation_id, report_json, healthy FROM kg_reconciliation WHERE tenant_id = ? ORDER BY created_at DESC LIMIT 1",
                [tenant_id],
            )
            row = db.fetchone()
        if not row:
            return None
        return {"runId": row[0], "createdAt": (_ts(row[1]) or _now()).isoformat(), "generationId": row[2], "report": _loads(row[3], {}), "healthy": bool(row[4])}

    def orphan_assertions(self, tenant_id: str, limit: int = 100) -> tuple[int, list[dict[str, str]]]:
        """Active edges whose object is not a known entity (unresolved targets)."""
        base = (
            "FROM kg_assertion_version a LEFT JOIN kg_entity e ON e.tenant_id = a.tenant_id AND e.entity_id = a.object_id "
            "WHERE a.tenant_id = ? AND a.recorded_to IS NULL AND a.object_id <> '' AND e.entity_id IS NULL"
        )
        with self.connect(read_only=True) as db:
            db.execute(f"SELECT count(*) {base}", [tenant_id])
            total = int(db.fetchone()[0])
            db.execute(
                f"SELECT a.assertion_id, a.predicate, a.subject_id, a.object_id {base} ORDER BY a.predicate, a.subject_id LIMIT ?",
                [tenant_id, max(1, limit)],
            )
            rows = db.fetchall()
        return total, [{"assertionId": r[0], "predicate": r[1], "subjectId": r[2], "objectId": r[3]} for r in rows]

    def duplicate_aliases(self, tenant_id: str) -> int:
        with self.connect(read_only=True) as db:
            db.execute(
                "SELECT count(*) FROM (SELECT provider, normalized_external_id FROM kg_entity_alias WHERE tenant_id = ? AND valid_to IS NULL GROUP BY 1, 2 HAVING count(*) > 1) d",
                [tenant_id],
            )
            return int(db.fetchone()[0])

    def stale_assertions(self, tenant_id: str, older_than: datetime) -> int:
        with self.connect(read_only=True) as db:
            db.execute(
                # Declared claims (review prerequisites) are never re-observed
                # by a collector; counting them made reconcile fail forever
                # three days after the first one was declared.
                "SELECT count(*) FROM kg_assertion_version WHERE tenant_id = ? AND recorded_to IS NULL AND last_observed_at < ? "
                "AND source_system <> 'review'",
                [tenant_id, older_than],
            )
            return int(db.fetchone()[0])

    def entity_type_counts(self, tenant_id: str) -> dict[str, int]:
        with self.connect(read_only=True) as db:
            db.execute("SELECT entity_type, count(*) FROM kg_entity WHERE tenant_id = ? GROUP BY 1", [tenant_id])
            return {str(row[0]): int(row[1]) for row in db.fetchall()}

    def predicate_counts(self, tenant_id: str) -> dict[str, int]:
        with self.connect(read_only=True) as db:
            db.execute("SELECT predicate, count(*) FROM kg_assertion_version WHERE tenant_id = ? AND recorded_to IS NULL GROUP BY 1", [tenant_id])
            return {str(row[0]): int(row[1]) for row in db.fetchall()}

    def single_valued_violations(self, tenant_id: str, predicate: str) -> int:
        """Subjects with more than one active object for a single-valued predicate."""
        with self.connect(read_only=True) as db:
            db.execute(
                "SELECT count(*) FROM (SELECT subject_id FROM kg_assertion_version WHERE tenant_id = ? AND predicate = ? AND recorded_to IS NULL GROUP BY subject_id HAVING count(*) > 1) v",
                [tenant_id, predicate],
            )
            return int(db.fetchone()[0])

    # --- saved views ----------------------------------------------------------

    _VIEW_COLUMNS = "tenant_id, view_id, owner, name, spec_json, notes, shared, created_at, updated_at, version"

    @staticmethod
    def _view(row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "viewId": row[1], "owner": row[2], "name": row[3], "spec": _loads(row[4], {}), "notes": row[5] or "",
            "shared": bool(row[6]), "createdAt": (_ts(row[7]) or _now()).isoformat(), "updatedAt": (_ts(row[8]) or _now()).isoformat(),
            "version": int(row[9] or 1),
        }

    def save_view(self, tenant_id: str, *, owner: str, name: str, spec: dict[str, Any], notes: str = "", shared: bool = False, view_id: str = "", expected_version: int | None = None) -> dict[str, Any]:
        """Create or update a saved view. Updates are optimistic on ``expected_version``."""
        now = _now()
        with self.connect() as db:
            self.set_tenant_context(db, tenant_id)
            if view_id:
                db.execute(f"SELECT {self._VIEW_COLUMNS} FROM kg_saved_view WHERE tenant_id = ? AND view_id = ?", [tenant_id, view_id])
                row = db.fetchone()
                if row is None:
                    raise LookupError(view_id)
                current = self._view(row)
                if current["owner"] != owner:
                    raise PermissionError("only the owner can change a saved view")
                if expected_version is not None and int(expected_version) != current["version"]:
                    raise RuntimeError(f"view is at version {current['version']}")
                db.execute(
                    "UPDATE kg_saved_view SET name = ?, spec_json = ?, notes = ?, shared = ?, updated_at = ?, version = version + 1 WHERE tenant_id = ? AND view_id = ?",
                    [name[:120], _json(spec), notes[:4000], bool(shared), now, tenant_id, view_id],
                )
            else:
                view_id = str(uuid.uuid4())
                db.execute(
                    "INSERT INTO kg_saved_view (tenant_id, view_id, owner, name, spec_json, notes, shared, created_at, updated_at, version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    [tenant_id, view_id, owner, name[:120], _json(spec), notes[:4000], bool(shared), now, now],
                )
            db.execute(f"SELECT {self._VIEW_COLUMNS} FROM kg_saved_view WHERE tenant_id = ? AND view_id = ?", [tenant_id, view_id])
            return self._view(db.fetchone())

    def saved_views(self, tenant_id: str, owner: str, limit: int = 100) -> list[dict[str, Any]]:
        """The caller's own views plus views others shared."""
        with self.connect(read_only=True) as db:
            db.execute(
                f"SELECT {self._VIEW_COLUMNS} FROM kg_saved_view WHERE tenant_id = ? AND (owner = ? OR shared) ORDER BY updated_at DESC LIMIT ?",
                [tenant_id, owner, max(1, min(limit, 500))],
            )
            return [self._view(row) for row in db.fetchall()]

    def get_view(self, tenant_id: str, view_id: str, owner: str) -> dict[str, Any] | None:
        with self.connect(read_only=True) as db:
            db.execute(f"SELECT {self._VIEW_COLUMNS} FROM kg_saved_view WHERE tenant_id = ? AND view_id = ? AND (owner = ? OR shared)", [tenant_id, view_id, owner])
            row = db.fetchone()
        return self._view(row) if row else None

    def delete_view(self, tenant_id: str, view_id: str, owner: str) -> bool:
        with self.connect() as db:
            db.execute("SELECT owner FROM kg_saved_view WHERE tenant_id = ? AND view_id = ?", [tenant_id, view_id])
            row = db.fetchone()
            if row is None:
                return False
            if row[0] != owner:
                raise PermissionError("only the owner can delete a saved view")
            db.execute("DELETE FROM kg_saved_view WHERE tenant_id = ? AND view_id = ?", [tenant_id, view_id])
        return True

