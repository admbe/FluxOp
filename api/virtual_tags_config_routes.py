"""HTTP routes for the virtual-tag editor and configuration transfer.

Every route requires Flux.Admin through ``require_admin``. The routes live
outside main.py so the editor can evolve without churning the shared app
module; main.py includes this router before its /api catch-all.

No ``from __future__ import annotations`` here: FastAPI resolves these
signatures at import time.
"""
import json
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from .auth import require_admin
from .virtual_tags_config import (
    MAX_UPLOAD_BYTES,
    SECTIONS,
    UPLOAD_FORMATS,
    VirtualTagConfigConflict,
    VirtualTagConfigError,
    detect_format,
    to_csv,
    to_xlsx,
)

router = APIRouter(prefix="/api/virtual-tags")

_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _database() -> Any:
    # Resolved per request so tests can patch api.main.database.
    from . import main

    return main.database


def _actor(session: dict[str, Any]) -> str:
    from .main import _principal_actor

    return _principal_actor(session)


def _invalid(error: VirtualTagConfigError) -> HTTPException:
    return HTTPException(
        status_code=422, detail={"message": str(error), **error.problems.as_dict()}
    )


def _conflict(error: VirtualTagConfigConflict) -> HTTPException:
    return HTTPException(
        status_code=409, detail={"message": str(error), "conflicts": error.conflicts}
    )


def _attachment(file_name: str) -> dict[str, str]:
    return {"Content-Disposition": f'attachment; filename="{file_name}"'}


async def _upload(request: Request) -> bytes:
    limit_mb = MAX_UPLOAD_BYTES // (1024 * 1024)
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"Uploads are limited to {limit_mb} MB.")
    body = await request.body()
    if len(body) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"Uploads are limited to {limit_mb} MB.")
    return body


def _upload_format(fmt: str, file_name: str) -> str:
    detected = detect_format(fmt, file_name)
    if detected not in UPLOAD_FORMATS:
        raise HTTPException(status_code=415, detail="Upload a .json, .csv or .xlsx file.")
    return detected


@router.get("/config/export")
def export_virtual_tag_config(
    format: str = Query(default="json", pattern="^(json|csv|xlsx)$"),
    section: str = Query(default="", pattern="^(dimensions|rules|overrides)?$"),
    session: dict[str, Any] = Depends(require_admin),
) -> Response:
    """Lossless JSON of the whole configuration, or CSV/XLSX for bulk editing."""
    stamp = date.today().isoformat()
    if format == "csv":
        if not section:
            raise HTTPException(
                status_code=422, detail="CSV export needs section=dimensions, rules or overrides."
            )
        document = _database().virtual_tag_config_document([section], actor=_actor(session))
        return Response(
            content=to_csv(section, document[section]),
            media_type="text/csv; charset=utf-8",
            headers=_attachment(f"flux-virtual-tag-{section}-{stamp}.csv"),
        )
    sections = [section] if section else list(SECTIONS)
    document = _database().virtual_tag_config_document(sections, actor=_actor(session))
    if format == "xlsx":
        return Response(
            content=to_xlsx(document),
            media_type=_XLSX_MEDIA_TYPE,
            headers=_attachment(f"flux-virtual-tags-{stamp}.xlsx"),
        )
    return Response(
        content=json.dumps(document, indent=2, ensure_ascii=False).encode("utf-8"),
        media_type="application/json",
        headers=_attachment(f"flux-virtual-tags-config-{stamp}.json"),
    )


@router.post("/config/import/dry-run")
async def dry_run_virtual_tag_import(
    request: Request,
    format: str = Query(default="", max_length=10),
    mode: str = Query(default="merge", max_length=10),
    fileName: str = Query(default="", max_length=260),
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Validate an uploaded file (raw request body) and diff it. Writes nothing."""
    content = await _upload(request)
    fmt = _upload_format(format, fileName)
    return await run_in_threadpool(
        _database().virtual_tag_config_dry_run,
        content,
        fmt=fmt,
        mode=mode,
        source_name=fileName,
    )


@router.post("/config/import/apply")
async def apply_virtual_tag_import(
    request: Request,
    format: str = Query(default="", max_length=10),
    mode: str = Query(default="merge", max_length=10),
    fileName: str = Query(default="", max_length=260),
    baseFingerprint: str = Query(default="", max_length=128),
    planFingerprint: str = Query(default="", max_length=128),
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Apply the same file the dry run checked, atomically, as an audited change set."""
    content = await _upload(request)
    fmt = _upload_format(format, fileName)
    try:
        return await run_in_threadpool(
            _database().apply_virtual_tag_config,
            content,
            fmt=fmt,
            mode=mode,
            source_name=fileName,
            actor=_actor(session),
            base_fingerprint=baseFingerprint,
            expected_plan_fingerprint=planFingerprint,
        )
    except VirtualTagConfigConflict as error:
        raise _conflict(error) from error
    except VirtualTagConfigError as error:
        raise _invalid(error) from error


@router.get("/config/change-sets")
def list_virtual_tag_change_sets(
    limit: int = Query(default=50, ge=1, le=200),
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return {"changeSets": _database().virtual_tag_change_sets(limit)}


@router.post("/config/change-sets/{change_set_id}/rollback")
def rollback_virtual_tag_change_set(
    change_set_id: str,
    dryRun: bool = Query(default=False),
    allowPartial: bool = Query(default=False),
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return _database().rollback_virtual_tag_change_set(
            change_set_id, _actor(session), dry_run=dryRun, allow_partial=allowPartial
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except VirtualTagConfigConflict as error:
        raise _conflict(error) from error


@router.get("/overrides")
def list_virtual_tag_overrides(
    search: str = Query(default="", max_length=400),
    tagKey: str = Query(default="", max_length=120),
    source: str = Query(default="", pattern="^(manual|imported)?$"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    _: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    return _database().virtual_tag_overrides_page(
        search=search, tag_key=tagKey, source=source, limit=limit, offset=offset
    )


@router.post("/overrides")
def save_virtual_tag_override(
    payload: dict[str, Any],
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return _database().save_virtual_tag_override(payload, _actor(session))
    except VirtualTagConfigError as error:
        raise _invalid(error) from error


@router.delete("/overrides")
def delete_virtual_tag_override(
    resourceId: str = Query(min_length=1, max_length=2000),
    tagKey: str = Query(min_length=1, max_length=120),
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return _database().delete_virtual_tag_override(resourceId, tagKey, _actor(session))
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/rules/reorder")
def reorder_virtual_tag_rules(
    payload: dict[str, Any],
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return _database().reorder_virtual_tag_rules(
            str(payload.get("tagKey") or ""), payload.get("ruleIds"), _actor(session)
        )
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except VirtualTagConfigError as error:
        raise _invalid(error) from error


@router.post("/dimensions/reorder")
def reorder_virtual_tag_dimensions(
    payload: dict[str, Any],
    session: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    try:
        return _database().reorder_virtual_tag_dimensions(payload.get("keys"), _actor(session))
    except VirtualTagConfigError as error:
        raise _invalid(error) from error
