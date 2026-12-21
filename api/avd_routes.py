"""HTTP routes for the Virtual Desktop page (docs/AVD-MONITORING.md).

Reader routes only, all ``GET /api/avd/*``, each taking the same filters:
``days`` (1-395, default 7), ``hostPools`` and ``subscriptions`` (comma
separated ARM ids / subscription ids). api.main includes this router ahead of
its /api catch-all; the database is looked up on api.main per request so tests
can patch it.

No ``from __future__ import annotations``: FastAPI resolves these signatures
at import time.
"""
from datetime import date
from typing import Any, Callable

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from . import avd_cost
from . import avd_estate
from . import avd_export
from . import avd_report as report
from . import avd_workbook
from .auth import require_reader

router = APIRouter()


def _main() -> Any:
    from . import main

    return main


def _filters(days: int, host_pools: str, subscriptions: str) -> report.AvdFilters:
    return report.AvdFilters.parse(days=days, host_pools=host_pools, subscriptions=subscriptions)


def _tab(builder: Callable[..., dict[str, Any]]):
    def endpoint(
        days: int = Query(default=report.DEFAULT_DAYS, ge=1, le=report.MAX_DAYS),
        hostPools: str = Query(default=""),
        subscriptions: str = Query(default=""),
        _: dict[str, Any] = Depends(require_reader),
    ) -> dict[str, Any]:
        return builder(_main().database, _filters(days, hostPools, subscriptions))

    endpoint.__name__ = f"avd_{builder.__name__}"
    endpoint.__doc__ = builder.__doc__
    return endpoint


@router.get("/api/avd/meta")
def avd_meta(_: dict[str, Any] = Depends(require_reader)) -> dict[str, Any]:
    """Filter options (host pools, subscriptions) and collection status."""
    return report.build_meta(_main().database)


router.add_api_route("/api/avd/overview", _tab(report.build_overview), methods=["GET"])
router.add_api_route("/api/avd/reliability", _tab(report.build_reliability), methods=["GET"])
router.add_api_route("/api/avd/errors", _tab(report.build_errors), methods=["GET"])
router.add_api_route("/api/avd/performance", _tab(report.build_performance), methods=["GET"])
router.add_api_route("/api/avd/session-hosts", _tab(report.build_session_hosts), methods=["GET"])
router.add_api_route("/api/avd/utilization", _tab(report.build_utilization), methods=["GET"])
router.add_api_route("/api/avd/clients", _tab(report.build_clients), methods=["GET"])
router.add_api_route("/api/avd/coverage", _tab(report.build_coverage), methods=["GET"])
router.add_api_route("/api/avd/cost", _tab(avd_cost.build_cost), methods=["GET"])


@router.get("/api/avd/estate")
def avd_estate_view(
    days: int = Query(default=30, ge=1, le=report.MAX_DAYS),
    hostPools: str = Query(default=""),
    subscriptions: str = Query(default=""),
    headroom: float = Query(default=avd_estate.DEFAULT_HEADROOM_PERCENT, ge=0, le=100),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """The whole estate's cost: per pool, shared, monthly and annual, with the
    reductions already measured and a planning figure at ``headroom`` percent."""
    return avd_estate.build_estate(_main().database, _filters(days, hostPools, subscriptions), headroom_percent=headroom)


@router.get("/api/avd/report")
def avd_report_workbook(
    days: int = Query(default=30, ge=1, le=report.MAX_DAYS),
    hostPools: str = Query(default=""),
    subscriptions: str = Query(default=""),
    headroom: float = Query(default=avd_estate.DEFAULT_HEADROOM_PERCENT, ge=0, le=100),
    _: dict[str, Any] = Depends(require_reader),
) -> Response:
    """The Virtual Desktop estate workbook (.xlsx): summary, host pools, profile
    storage, shared resources, daily cost, demand, users and session hosts,
    in the house style of the executive and disk-tiering workbooks."""
    content = avd_workbook.build_avd_workbook(
        _main().database, _filters(days, hostPools, subscriptions), headroom_percent=headroom,
    )
    if content is None:
        raise HTTPException(status_code=409, detail="No Azure Virtual Desktop cost has been collected yet; the workbook has nothing to report.")
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{avd_workbook.workbook_filename(date.today())}"'},
    )


@router.get("/api/avd/export")
def avd_export_table(
    dataset: str = Query(default="cost"),
    format: str = Query(default="csv", pattern="^(csv|xlsx)$"),
    days: int = Query(default=report.DEFAULT_DAYS, ge=1, le=report.MAX_DAYS),
    hostPools: str = Query(default=""),
    subscriptions: str = Query(default=""),
    _: dict[str, Any] = Depends(require_reader),
) -> Any:
    """One Virtual Desktop table as CSV or XLSX, under the page's filters."""
    definition = avd_export.DATASETS.get(dataset)
    if definition is None:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown dataset '{dataset}'; expected one of {', '.join(sorted(avd_export.DATASETS))}.",
        )
    main = _main()
    filters = _filters(days, hostPools, subscriptions)
    rows = avd_export.rows_for(main.database, definition, filters)
    return main._tabular_export(
        list(definition.fields),
        rows,
        f"flux-avd-{dataset}",
        format,
        filters={"days": days, "hostPools": hostPools, "subscriptions": subscriptions},
        metadata={"dataset": definition.label},
    )


@router.get("/api/avd/users")
def avd_users(
    days: int = Query(default=report.DEFAULT_DAYS, ge=1, le=report.MAX_DAYS),
    hostPools: str = Query(default=""),
    subscriptions: str = Query(default=""),
    search: str = Query(default="", max_length=200),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """Users in the window, busiest first (at most 500; ``search`` filters by UPN)."""
    return report.build_users(_main().database, _filters(days, hostPools, subscriptions), search=search)


@router.get("/api/avd/users/detail")
def avd_user_detail(
    user: str = Query(min_length=1, max_length=320),
    days: int = Query(default=report.DEFAULT_DAYS, ge=1, le=report.MAX_DAYS),
    hostPools: str = Query(default=""),
    subscriptions: str = Query(default=""),
    _: dict[str, Any] = Depends(require_reader),
) -> dict[str, Any]:
    """One user's connections and errors in the window, newest first."""
    return report.build_user_detail(_main().database, _filters(days, hostPools, subscriptions), user)
