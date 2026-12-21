"""HTTP routes: the AutoSchedule mapping.

Flux.Admin routes under /api/admin/vm-schedules. api.main includes this router
ahead of its /api catch-all, and the default SlowAPIMiddleware limit applies.
The database is looked up on api.main per request, so these routes serve what
the rest of the API serves.
"""

# No postponed annotations: FastAPI reads these signatures at import.
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse

from . import vm_schedules as schedules
from .auth import require_admin

router = APIRouter()

def _main() -> Any:
    from . import main

    return main


# -- the AutoSchedule mapping (Flux.Admin) ----------------------------------------


def _parsed(parse: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return parse(*args, **kwargs)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get("/api/admin/vm-schedules")
def vm_schedules(_: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    """The mapping in force (stored, or the documented defaults) and the defaults."""
    return schedules.schedule_admin_payload(_main().database.vm_power_schedule_config())


@router.put("/api/admin/vm-schedules")
def replace_vm_schedules(
    payload: dict[str, Any] = Body(...),
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Replace the whole mapping. An empty list stores an empty mapping."""
    main = _main()
    if "schedules" not in payload:
        raise HTTPException(
            status_code=422,
            detail='Send {"schedules": [...]}. An empty list stores an empty mapping.',
        )
    items = _parsed(schedules.parse_schedules, payload["schedules"])
    config = main.database.replace_vm_power_schedules(items, actor=main._principal_actor(principal))
    return schedules.schedule_admin_payload(config)


@router.post("/api/admin/vm-schedules/reset")
def reset_vm_schedules(_: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    """Remove the stored mapping: the documented defaults apply again."""
    return schedules.schedule_admin_payload(_main().database.reset_vm_power_schedules())


@router.put("/api/admin/vm-schedules/{tag_value:path}")
def put_vm_schedule(
    tag_value: str,
    payload: dict[str, Any] = Body(...),
    principal: dict[str, Any] = Depends(require_admin),
) -> JSONResponse:
    """Add one tag value's schedule (201), or replace it in any case (200)."""
    main = _main()
    schedule = _parsed(schedules.parse_schedule, payload, tag_value=tag_value)
    current = main.database.vm_power_schedule_config()
    created = current.lookup(schedule.tag_value) is None
    config = main.database.replace_vm_power_schedules(
        schedules.with_schedule(current.schedules, schedule),
        actor=main._principal_actor(principal),
    )
    return JSONResponse(
        status_code=201 if created else 200,
        content=schedules.schedule_admin_payload(config) | {"created": created},
    )


@router.delete("/api/admin/vm-schedules/{tag_value:path}")
def delete_vm_schedule(
    tag_value: str,
    principal: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Remove one tag value's schedule, matched ignoring case. Its VMs then
    carry a tag value with no known schedule."""
    main = _main()
    current = main.database.vm_power_schedule_config()
    if current.lookup(tag_value) is None:
        raise HTTPException(status_code=404, detail="The mapping has no such tag value.")
    config = main.database.replace_vm_power_schedules(
        schedules.without_schedule(current.schedules, tag_value),
        actor=main._principal_actor(principal),
    )
    return schedules.schedule_admin_payload(config) | {"deleted": True}
