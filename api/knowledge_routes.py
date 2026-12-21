"""HTTP routes for the knowledge service: ``GET /api/knowledge/*``.

Read-only. Every route resolves the caller's scope from the session and
passes it to the service; the client never supplies authorization, query
text or arbitrary ids beyond an entity reference. Mounted only when
FLUX_KNOWLEDGE_ENABLED is on (api.main), and the service is built lazily on
first use so a knowledge outage cannot block startup.

No ``from __future__ import annotations``: FastAPI resolves these signatures
at import time.
"""
from typing import Any
import gzip
import json

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response

from pydantic import BaseModel, Field

from .auth import require_admin, require_reader
from .knowledge import hooks
from .knowledge.authorization import Scope
from .knowledge.service import Conflict, Forbidden, KnowledgeService, NotFound, parse_instant
from .knowledge.store import KnowledgeStore

router = APIRouter()

_service: KnowledgeService | None = None


def _main() -> Any:
    from . import main

    return main


def build_store(settings: Any) -> KnowledgeStore:
    return KnowledgeStore(
        database_url=settings.knowledge_database_url,
        duckdb_path=settings.knowledge_duckdb_path,
    )


def service() -> KnowledgeService:
    global _service
    if _service is None:
        main = _main()
        store = build_store(main.settings)
        store.init()
        _service = KnowledgeService(store, main.database, tenant_id=tenant_id(main.settings))
        hooks.register(_outbox_listener)
    return _service


def _outbox_listener(kind: str, items: list[Any]) -> None:
    """Tag writes land in the knowledge outbox as durable, deduplicated events."""
    current = _service
    if current is None:
        return
    for item in items:
        resource_id = str(item.get("resourceId") or "").lower()
        key = f"{resource_id}|{item.get('tagKey', '')}"
        current.store.enqueue(current.tenant_id, kind, dict(item), dedupe_key=key)


def reset_service() -> None:
    """Tests swap the database; drop the cached service so it is rebuilt."""
    global _service
    if _service is not None:
        hooks.unregister(_outbox_listener)
        _service.store.close()
    _service = None


def _instant(value: str, name: str):
    try:
        return parse_instant(value)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=f"{name} must be an ISO-8601 instant") from error


def tenant_id(settings: Any) -> str:
    return str(getattr(settings, "entra_tenant_id", "") or "default")


def _scope(request: Request, session: dict[str, Any]) -> Scope:
    return Scope.from_session(tenant_id(_main().settings), session)


def _guard(call):
    try:
        return call()
    except NotFound as error:
        raise HTTPException(status_code=404, detail=f"Entity or assertion not found within your accessible scope: {error}") from error
    except Forbidden as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    except Conflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get("/api/knowledge/status")
def knowledge_status(_: dict[str, Any] = Depends(require_reader)) -> dict[str, Any]:
    """Active generation, counts and the predicate dictionary."""
    return service().status()


@router.get("/api/knowledge/entities")
def knowledge_search(
    request: Request,
    search: str = Query(default="", max_length=200),
    entityType: str = Query(default="", max_length=40),
    limit: int = Query(default=25, ge=1, le=100),
    session: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Entities whose name or id contains ``search``."""
    return service().search_entities(search, _scope(request, session), entity_type=entityType, limit=limit)


@router.get("/api/knowledge/entity")
def knowledge_entity(
    request: Request,
    id: str = Query(min_length=1, max_length=1024),
    knownAt: str = Query(default="", max_length=40),
    asOf: str = Query(default="", max_length=40),
    session: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """One entity by knowledge id or ARM id, with its classifications and reviews."""
    known_at, as_of = _instant(knownAt, "knownAt"), _instant(asOf, "asOf")
    return _guard(lambda: service().get_entity(id, _scope(request, session), known_at=known_at, as_of=as_of))


@router.get("/api/knowledge/neighbors")
def knowledge_neighbors(
    request: Request,
    id: str = Query(min_length=1, max_length=1024),
    predicates: str = Query(default="", max_length=500),
    direction: str = Query(default="both", pattern="^(in|out|both)$"),
    limit: int = Query(default=100, ge=1, le=300),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    knownAt: str = Query(default="", max_length=40),
    asOf: str = Query(default="", max_length=40),
    session: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """One-hop typed neighbourhood with provenance on every edge.

    ``knownAt`` replays what Flux had recorded at that instant; ``asOf``
    selects claims valid in the world at that instant."""
    wanted = [item.strip().upper() for item in predicates.split(",") if item.strip()]
    known_at, as_of = _instant(knownAt, "knownAt"), _instant(asOf, "asOf")
    return _guard(
        lambda: service().get_neighbors(
            id, _scope(request, session), predicates=wanted, direction=direction, limit=limit, offset=offset,
            known_at=known_at, as_of=as_of,
        )
    )


@router.get("/api/knowledge/assertion")
def knowledge_assertion(
    request: Request,
    id: str = Query(min_length=1, max_length=64),
    knownAt: str = Query(default="", max_length=40),
    session: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Why a relationship is asserted: versions, method, evidence records."""
    known_at = _instant(knownAt, "knownAt")
    return _guard(lambda: service().explain_relationship(id, _scope(request, session), known_at=known_at))


class ReviewRequest(BaseModel):
    assertionId: str = Field(min_length=1, max_length=64)
    decision: str = Field(pattern="^(confirmed|rejected)$")
    rationale: str = Field(min_length=1, max_length=2000)
    expectedVersion: int = Field(ge=1)
    expiresInDays: int | None = Field(default=None, ge=1, le=3650)


@router.post("/api/knowledge/reviews")
def knowledge_review(
    request: Request,
    body: ReviewRequest,
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Confirm or reject a classification. Admin only; version-checked; a
    confirmation writes a manual virtual-tag override through the tag service."""
    return _guard(
        lambda: service().record_review(
            _scope(request, session), assertion_id=body.assertionId, decision=body.decision, rationale=body.rationale,
            expected_version=body.expectedVersion, expires_in_days=body.expiresInDays,
        )
    )


@router.get("/api/knowledge/reviews")
def knowledge_reviews(
    request: Request,
    id: str = Query(min_length=1, max_length=1024),
    session: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Review history for an entity."""
    return _guard(lambda: service().reviews(id, _scope(request, session)))


class ViewRequest(BaseModel):
    """A GraphViewSpec; validated by the service, never trusted for authorization."""
    roots: list[str] = Field(min_length=1, max_length=10)
    mode: str = Field(default="neighborhood", max_length=20)
    predicates: list[str] | None = Field(default=None, max_length=10)
    direction: str | None = Field(default=None, max_length=5)
    depth: int = Field(default=2, ge=1, le=4)
    limit: dict[str, int] | None = None
    filters: dict[str, Any] | None = None
    time: dict[str, str | None] | None = None
    explanation: str = Field(default="", max_length=500)


@router.post("/api/knowledge/view")
def knowledge_view(
    request: Request,
    body: ViewRequest,
    session: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Bounded graph view: nodes, edges, groups, effective spec, truncation."""
    from .knowledge.graph import InvalidView

    def call():
        try:
            return service().build_view(body.model_dump(exclude_none=True), _scope(request, session))
        except InvalidView as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    return _guard(call)


class SaveViewRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    spec: dict[str, Any]
    notes: str = Field(default="", max_length=4000)
    shared: bool = False
    viewId: str = Field(default="", max_length=64)
    expectedVersion: int | None = Field(default=None, ge=1)


@router.get("/api/knowledge/views")
def knowledge_views(request: Request, session: dict[str, Any] = Depends(require_reader)) -> dict[str, Any]:
    """The caller's saved views plus views shared with everyone."""
    return service().saved_views(_scope(request, session))


@router.post("/api/knowledge/views")
def knowledge_save_view(request: Request, body: SaveViewRequest, session: dict[str, Any] = Depends(require_reader)) -> dict[str, Any]:
    """Create or update (owner only, version-checked) a saved view."""
    from .knowledge.graph import InvalidView

    def call():
        try:
            return service().save_view(
                _scope(request, session), name=body.name, spec=body.spec, notes=body.notes, shared=body.shared,
                view_id=body.viewId, expected_version=body.expectedVersion,
            )
        except InvalidView as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    return _guard(call)


@router.get("/api/knowledge/views/{view_id}")
def knowledge_get_view(request: Request, view_id: str = Path(min_length=1, max_length=64), session: dict[str, Any] = Depends(require_reader)) -> dict[str, Any]:
    return _guard(lambda: service().get_view(view_id, _scope(request, session)))


@router.delete("/api/knowledge/views/{view_id}")
def knowledge_delete_view(request: Request, view_id: str = Path(min_length=1, max_length=64), session: dict[str, Any] = Depends(require_reader)) -> dict[str, Any]:
    return _guard(lambda: service().delete_view(view_id, _scope(request, session)))


@router.get("/api/knowledge/recommendation")
def knowledge_recommendation(
    request: Request,
    id: str = Query(min_length=1, max_length=1024),
    session: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """A recommendation's targets, decisions, prerequisites and execution state; or, for a resource, the recommendations targeting it."""
    return _guard(lambda: service().get_recommendation_context(id, _scope(request, session)))


class PrerequisiteRequest(BaseModel):
    recommendation: str = Field(min_length=1, max_length=1024)
    requires: str = Field(min_length=1, max_length=1024)
    rationale: str = Field(min_length=1, max_length=2000)


@router.post("/api/knowledge/prerequisites")
def knowledge_prerequisite(
    request: Request,
    body: PrerequisiteRequest,
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Declare that one recommendation must wait for another (admin; cycles refused)."""
    return _guard(lambda: service().add_prerequisite(_scope(request, session), recommendation=body.recommendation, requires=body.requires, rationale=body.rationale))


@router.get("/api/knowledge/avd/unattributed")
def knowledge_avd_unattributed(
    request: Request,
    days: int = Query(default=30, ge=1, le=395),
    session: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """AVD spend the cost service could not attribute to a pool, with a reason and remedy per resource."""
    return _guard(lambda: service().get_avd_unattributed(_scope(request, session), days=days))


@router.get("/api/knowledge/estate-map")
def knowledge_estate_map(request: Request, session: dict[str, Any] = Depends(require_reader)) -> Response:
    """The estate-wide map: nodes, membership and traffic edges, facets and limits (docs/ESTATE-MAP.md §2).

    Built once per generation and analytics publication; filtered to the caller's scope on every request.
    The payload is several MB of JSON on a real estate, so it is gzipped here when the client accepts it;
    the app has no global compression (it would buffer Ask Flux's streamed answers)."""
    payload = _guard(lambda: service().get_estate_map(_scope(request, session)))
    body = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
    headers = {"Cache-Control": "private, no-store", "Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", "").lower() and len(body) > 1024:
        return Response(gzip.compress(body, compresslevel=5), media_type="application/json", headers={**headers, "Content-Encoding": "gzip"})
    return Response(body, media_type="application/json", headers=headers)


class RollbackRequest(BaseModel):
    generationId: str = Field(min_length=1, max_length=64)


@router.post("/api/knowledge/rollback")
def knowledge_rollback(
    request: Request,
    body: RollbackRequest,
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Make an earlier generation active; reads are then pinned to what Flux knew then."""
    return _guard(lambda: service().rollback(body.generationId, _scope(request, session)))


@router.get("/api/knowledge/cost")
def knowledge_cost(
    request: Request,
    id: str = Query(min_length=1, max_length=1024),
    days: int = Query(default=30, ge=1, le=395),
    session: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Cost context from the governed cost services, with the graph's inclusion paths."""
    return _guard(lambda: service().get_cost_context(id, _scope(request, session), days=days))
