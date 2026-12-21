"""Opportunity acknowledgements: planned, accepted risk, snoozed, or linked to
the current right-sizing plan board.

Current state is one row per opportunity id in the operational store
(PostgreSQL in production), and every change is appended to a history table
for audit. The opportunity list itself is analytical (DuckDB snapshot), so
the two planes are joined here in Python: ``FluxDatabase.opportunities``
loads the acknowledgements before its analytical read, resolves them against
the materialized opportunity rows, and filters with an ordinary list
parameter.

Identity
--------
Opportunity ids are deterministic strings, not per-sync ids:
``inventory:<resource id>:<kind>``, ``flux:<rule>:<resource id>`` and
``advisor:<Azure recommendation id>``. An acknowledgement keyed on the id
therefore survives an ordinary sync. The id listed for one underlying action
can still change: where Advisor and Flux corroborate the same resource and
family only the Advisor row is listed, so the visible id flips when Advisor
starts or stops reporting it, and Advisor can re-issue a recommendation
under a new id. An acknowledgement whose id is no longer listed therefore
re-attaches to the one current opportunity with the same (resource, family)
key. When several current opportunities share that key (subscription-scope
Advisor recommendations usually do) it attaches to none of them, rather than
hiding unrelated work.

Snoozes expire on read. Nothing rewrites the row when a snooze ends: the
opportunity returns to the open view, and the row and its history keep the
record of the snooze.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable
from uuid import uuid4

STATUSES = ("none", "planned", "accepted_risk", "snoozed")
SNOOZE_DAYS = (30, 60)
PLAN_ACTIONS = ("keep", "associate", "remove")
FILTERS = (
    "open", "acknowledged", "planned", "accepted_risk", "snoozed", "in_plan", "all",
)
FILTER_PATTERN = "^(" + "|".join(FILTERS) + ")$"
BULK_LIMIT = 500
VM_RESOURCE_TYPE = "microsoft.compute/virtualmachines"
# Joins a (resource id, family) key into one string for list parameters;
# ASCII unit separator, which neither part can contain.
SEMANTIC_KEY_SEPARATOR = "\x1f"

# Flat columns appended to the Opportunities CSV/XLSX export.
EXPORT_FIELDS = (
    "acknowledgementStatus", "acknowledgementNote", "snoozeUntil",
    "planBoardId", "planBoardName", "planPlacement",
    "acknowledgedBy", "acknowledgedAt",
)

# Column labels as RightsizingPlanPage shows them.
_SPECIAL_BUCKET_LABELS = {
    "__review__": "Keep on demand",
    "__savingsplan__": "Savings Plan candidates",
    "__decommission__": "Decommission",
    "__excluded__": "Excluded",
}
# The board's own "assigned" count treats these as not placed.
_UNPLACED_BUCKETS = frozenset({"__unassigned__", "__nodata__"})

_CURRENT_COLUMNS = (
    "opportunity_id, status, snooze_days, snooze_until, note, plan_board_id, "
    "resource_id, family, updated_by, updated_at"
)
_HISTORY_COLUMNS = (
    "id, opportunity_id, changes, status, snooze_days, snooze_until, note, "
    "plan_board_id, actor, occurred_at"
)


class OpportunityNotFound(LookupError):
    """The opportunity is not in the current analytical snapshot."""


class PlanBoardNotFound(LookupError):
    """The requested right-sizing board does not exist."""


def utc_now() -> datetime:
    """Clock for snooze expiry and audit stamps; tests substitute a fixed time."""
    return datetime.now(timezone.utc)


def _timestamp(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: Any) -> str | None:
    stamp = _timestamp(value)
    return stamp.astimezone(timezone.utc).isoformat() if stamp else None


def _record(row: Any) -> dict[str, Any]:
    return {
        "opportunityId": str(row[0]),
        "status": str(row[1] or "none"),
        "snoozeDays": int(row[2]) if row[2] is not None else None,
        "snoozeUntil": _timestamp(row[3]),
        "note": str(row[4] or ""),
        "planBoardId": str(row[5] or ""),
        "resourceId": str(row[6] or ""),
        "family": str(row[7] or ""),
        "updatedBy": str(row[8] or ""),
        "updatedAt": _timestamp(row[9]),
    }


def _history(row: Any) -> dict[str, Any]:
    return {
        "opportunityId": str(row[1]),
        "changes": [part for part in str(row[2] or "").split(",") if part],
        "status": str(row[3] or "none"),
        "snoozeDays": int(row[4]) if row[4] is not None else None,
        "snoozeUntil": _iso(row[5]),
        "note": str(row[6] or ""),
        "planBoardId": str(row[7] or ""),
        "actor": str(row[8] or ""),
        "occurredAt": _iso(row[9]),
    }


# -- state ---------------------------------------------------------------


def snooze_expired(record: dict[str, Any] | None, now: datetime) -> bool:
    if not record or record.get("status") != "snoozed":
        return False
    until = _timestamp(record.get("snoozeUntil"))
    return until is None or until <= now


def effective_status(record: dict[str, Any] | None, now: datetime) -> str:
    """The status in force at ``now``: an ended snooze reads as ``none``."""
    if not record:
        return "none"
    status = str(record.get("status") or "none")
    if status not in STATUSES or snooze_expired(record, now):
        return "none"
    return status


def is_hidden(record: dict[str, Any] | None, now: datetime) -> bool:
    """Acknowledged items leave the default (open) view."""
    return effective_status(record, now) != "none" or bool(
        record and record.get("planBoardId")
    )


def matches_filter(record: dict[str, Any] | None, now: datetime, name: str) -> bool:
    if name == "all":
        return True
    if name == "open":
        return not is_hidden(record, now)
    if name == "acknowledged":
        return is_hidden(record, now)
    if name == "in_plan":
        return bool(record and record.get("planBoardId"))
    return effective_status(record, now) == name


def next_state(
    previous: dict[str, Any] | None,
    *,
    status: str | None,
    snooze_days: int | None,
    note: str | None,
    plan_action: str,
    board_id: str,
    now: datetime,
) -> tuple[dict[str, Any], list[str]]:
    """Apply one requested change; returns the new state and the fields that
    actually changed (empty means the request was a no-op).

    ``status`` and ``note`` of None keep the current value, so linking a plan
    board never resets a snooze. Choosing a snooze always restarts it from
    ``now``; choosing the status already in force changes nothing.
    """
    prior = previous or {}
    state = {
        "status": str(prior.get("status") or "none"),
        "snoozeDays": prior.get("snoozeDays"),
        "snoozeUntil": _timestamp(prior.get("snoozeUntil")),
        "note": str(prior.get("note") or ""),
        "planBoardId": str(prior.get("planBoardId") or ""),
    }
    changes: list[str] = []
    if status is not None and (
        status == "snoozed" or status != effective_status(previous, now)
    ):
        if status == "snoozed":
            days = int(snooze_days or 0)
            state.update(
                status="snoozed",
                snoozeDays=days,
                snoozeUntil=now + timedelta(days=days),
            )
        else:
            state.update(status=status, snoozeDays=None, snoozeUntil=None)
        changes.append("status")
    if note is not None and note != state["note"]:
        state["note"] = note
        changes.append("note")
    if plan_action == "associate" and board_id and board_id != state["planBoardId"]:
        state["planBoardId"] = board_id
        changes.append("plan")
    elif plan_action == "remove" and state["planBoardId"]:
        state["planBoardId"] = ""
        changes.append("plan")
    return state, changes


# -- identity resolution ---------------------------------------------------


def _semantic_key(resource_id: str, family: str) -> tuple[str, str] | None:
    resource = str(resource_id or "").strip().lower()
    family = str(family or "").strip()
    if not resource or not family:
        return None
    return resource, family


def resolve_acknowledgements(
    current: Iterable[tuple[str, str, str]],
    records: Iterable[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Map each current opportunity id to the acknowledgement that applies.

    ``current`` holds (opportunity id, resource id, family) for every listed
    opportunity. An exact id match always wins. A record whose id is no
    longer listed attaches to the single listed opportunity sharing its
    (resource, family) key, provided that opportunity has no record of its
    own; among several such records the most recently updated wins.
    """
    by_id = {record["opportunityId"]: record for record in records}
    if not by_id:
        return {}
    resolved: dict[str, dict[str, Any]] = {}
    owners: dict[tuple[str, str], set[str]] = {}
    listed: set[str] = set()
    for opportunity_id, resource_id, family in current:
        listed.add(opportunity_id)
        record = by_id.get(opportunity_id)
        if record is not None:
            resolved[opportunity_id] = {**record, "matchedBy": "id"}
        key = _semantic_key(resource_id, family)
        if key is not None:
            owners.setdefault(key, set()).add(opportunity_id)
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    orphans = sorted(
        (record for opportunity_id, record in by_id.items() if opportunity_id not in listed),
        key=lambda record: _timestamp(record.get("updatedAt")) or oldest,
        reverse=True,
    )
    for record in orphans:
        key = _semantic_key(record.get("resourceId", ""), record.get("family", ""))
        candidates = owners.get(key) if key else None
        if not candidates or len(candidates) != 1:
            continue
        (target,) = candidates
        if target not in resolved:
            resolved[target] = {**record, "matchedBy": "resource_family"}
    return resolved


def filter_condition(
    name: str, resolved: dict[str, dict[str, Any]], now: datetime
) -> tuple[str | None, list[Any]]:
    """A DuckDB predicate over ``opportunity_id`` for the named view."""
    if name == "all":
        return None, []
    if name == "open":
        hidden = sorted(key for key, record in resolved.items() if is_hidden(record, now))
        if not hidden:
            return None, []
        return "NOT list_contains(CAST(? AS VARCHAR[]), opportunity_id)", [hidden]
    selected = sorted(
        key for key, record in resolved.items() if matches_filter(record, now, name)
    )
    if not selected:
        return "FALSE", []
    return "list_contains(CAST(? AS VARCHAR[]), opportunity_id)", [selected]


def acknowledgement_counts(
    scope_ids: Iterable[str], resolved: dict[str, dict[str, Any]], now: datetime
) -> dict[str, int]:
    """Per-view counts over the opportunities the other filters select."""
    counts = {
        "open": 0, "acknowledged": 0, "planned": 0, "acceptedRisk": 0,
        "snoozed": 0, "inPlan": 0, "expiredSnoozes": 0,
    }
    names = {"planned": "planned", "accepted_risk": "acceptedRisk", "snoozed": "snoozed"}
    for opportunity_id in scope_ids:
        record = resolved.get(opportunity_id)
        counts["acknowledged" if is_hidden(record, now) else "open"] += 1
        if record is None:
            continue
        state = names.get(effective_status(record, now))
        if state:
            counts[state] += 1
        if record.get("planBoardId"):
            counts["inPlan"] += 1
        if snooze_expired(record, now):
            counts["expiredSnoozes"] += 1
    return counts


def hidden_semantic_keys(
    records: Iterable[dict[str, Any]], now: datetime
) -> list[str]:
    """(resource id, family) keys of the acknowledgements that hide their
    opportunity from the open view, joined with SEMANTIC_KEY_SEPARATOR.

    For reads that count by resource and family rather than by opportunity
    id -- the Overview's valuation tiles read ``opportunity_valuation_current``,
    one row per (resource, family) -- so their counts follow the same
    open-by-default rule as the Opportunities list. A record's resource and
    family were written from the opportunity it was set on, so the key names
    the same action the list hides by id (see
    :func:`resolve_acknowledgements`).
    """
    keys: set[str] = set()
    for record in records:
        if not is_hidden(record, now):
            continue
        key = _semantic_key(record.get("resourceId", ""), record.get("family", ""))
        if key is not None:
            keys.add(SEMANTIC_KEY_SEPARATOR.join(key))
    return sorted(keys)


def semantic_key_sql(resource_column: str, family_column: str) -> str:
    """DuckDB expression producing the strings :func:`hidden_semantic_keys`
    returns, from a row's resource id and family columns."""
    return (
        f"lower({resource_column}) || chr({ord(SEMANTIC_KEY_SEPARATOR)})"
        f" || {family_column}"
    )


# -- presentation ------------------------------------------------------------


def public_acknowledgement(
    record: dict[str, Any], now: datetime, boards: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    plan_board_id = str(record.get("planBoardId") or "")
    board = boards.get(plan_board_id) if plan_board_id else None
    snoozed = record.get("status") == "snoozed"
    return {
        "status": effective_status(record, now),
        "snoozeDays": record.get("snoozeDays") if snoozed else None,
        "snoozeUntil": _iso(record.get("snoozeUntil")) if snoozed else None,
        "snoozeExpired": snooze_expired(record, now),
        "note": str(record.get("note") or ""),
        "planBoardId": plan_board_id,
        "planBoardName": str(board["name"]) if board else "",
        "planBoardMissing": bool(plan_board_id) and board is None,
        "hidden": is_hidden(record, now),
        "matchedBy": str(record.get("matchedBy") or "id"),
        "recordedOpportunityId": str(record.get("opportunityId") or ""),
        "updatedBy": str(record.get("updatedBy") or ""),
        "updatedAt": _iso(record.get("updatedAt")),
    }


def is_vm_opportunity(item: dict[str, Any]) -> bool:
    return (
        str(item.get("resourceType") or "").lower() == VM_RESOURCE_TYPE
        and bool(item.get("resourceId"))
    )


def _empty_plan_context() -> dict[str, Any]:
    return {"currentBoardId": "", "boards": {}, "assignments": {}, "buckets": {}}


def plan_placement(
    board_id: str, vm_key: str, context: dict[str, Any]
) -> dict[str, Any] | None:
    """Where the plan board already places this VM, or None if it doesn't."""
    entry = context["assignments"].get((board_id, vm_key))
    if entry is None or entry[0] in _UNPLACED_BUCKETS:
        return None
    bucket_key, decision = entry
    label = _SPECIAL_BUCKET_LABELS.get(bucket_key)
    if label is None:
        bucket = context["buckets"].get(bucket_key)
        label = (
            f"{bucket[0]} · {bucket[1]}"
            if bucket
            else bucket_key.split(":", 1)[-1].replace("|", " · ")
        )
    board = context["boards"].get(board_id) or {}
    return {
        "boardId": board_id,
        "boardName": str(board.get("name") or ""),
        "bucketKey": bucket_key,
        "label": label,
        "decision": decision,
    }


def _item_placement(
    item: dict[str, Any], record: dict[str, Any] | None, context: dict[str, Any]
) -> dict[str, Any] | None:
    """Placement on the linked board, or on the current plan board when the
    opportunity isn't linked yet (so the UI can say it is already planned)."""
    if not is_vm_opportunity(item):
        return None
    board_id = str((record or {}).get("planBoardId") or context["currentBoardId"])
    if not board_id:
        return None
    return plan_placement(board_id, str(item["resourceId"]).lower(), context)


def _current_plan(context: dict[str, Any]) -> dict[str, Any] | None:
    board = context["boards"].get(context["currentBoardId"])
    if board is None:
        return None
    return {
        "boardId": board["id"],
        "boardName": board["name"],
        "isPrimary": board["isPrimary"],
    }


def acknowledgement_export_fields(item: dict[str, Any]) -> dict[str, Any]:
    acknowledgement = item.get("acknowledgement") or {}
    placement = item.get("planPlacement") or {}
    linked = bool(acknowledgement.get("planBoardId"))
    active_snooze = acknowledgement.get("status") == "snoozed"
    return {
        "acknowledgementStatus": acknowledgement.get("status") or "none",
        "acknowledgementNote": acknowledgement.get("note") or "",
        "snoozeUntil": (acknowledgement.get("snoozeUntil") or "") if active_snooze else "",
        "planBoardId": acknowledgement.get("planBoardId") or "",
        "planBoardName": acknowledgement.get("planBoardName") or "",
        "planPlacement": (placement.get("label") or "") if linked else "",
        "acknowledgedBy": acknowledgement.get("updatedBy") or "",
        "acknowledgedAt": acknowledgement.get("updatedAt") or "",
    }


def acknowledgement_actor(session: dict[str, Any]) -> str:
    """Audit attribution, in the order cost anomaly review_status uses."""
    user = session.get("user") or {}
    return str(user.get("email") or user.get("displayName") or user.get("id") or "admin")


# Opportunities someone decided to leave alone, or not to act on yet, stay out
# of the ServiceNow remediation package by default. Planned work stays in.
REMEDIATION_EXCLUDED_STATUSES = ("accepted_risk", "snoozed")


def remediation_exclusions(
    candidates: Iterable[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Split remediation candidates into those to package and a count, by
    acknowledgement status, of those left out.

    The status is the one in force (``item["acknowledgement"]["status"]``), so
    an opportunity whose snooze has ended is packaged again.
    """
    kept: list[dict[str, Any]] = []
    excluded = {status: 0 for status in REMEDIATION_EXCLUDED_STATUSES}
    for item in candidates:
        status = str((item.get("acknowledgement") or {}).get("status") or "none")
        if status in excluded:
            excluded[status] += 1
        else:
            kept.append(item)
    return kept, excluded


class OpportunityAcknowledgementMixin:
    """FluxDatabase methods for opportunity acknowledgements."""

    def opportunity_acknowledgement_records(self) -> list[dict[str, Any]]:
        with self.operational_connect(read_only=True) as db:
            rows = db.execute(
                f"SELECT {_CURRENT_COLUMNS} FROM opportunity_acknowledgements"
            ).fetchall()
        return [_record(row) for row in rows]

    # -- hook for FluxDatabase.overview ---------------------------------------

    def _overview_acknowledgement_scope(self) -> dict[str, Any]:
        """Operational read for ``FluxDatabase.overview``, taken before the
        analytical connection opens.

        Returns ``hidden_sql``, a DuckDB predicate over a row's
        ``resource_id`` and ``opportunity_type`` that is TRUE when the
        opportunity is acknowledged out of the open view, and ``params``,
        its bound parameters. Without acknowledgements the predicate is a
        constant FALSE and binds nothing.
        """
        keys = hidden_semantic_keys(
            self.opportunity_acknowledgement_records(), utc_now()
        )
        if not keys:
            return {"hidden_sql": "FALSE", "params": []}
        return {
            "hidden_sql": (
                "list_contains(CAST(? AS VARCHAR[]), "
                f"{semantic_key_sql('resource_id', 'opportunity_type')})"
            ),
            "params": [keys],
        }

    # -- hooks for FluxDatabase.opportunities --------------------------------

    def _opportunity_acknowledgement_scope(self, acknowledgement: str) -> dict[str, Any]:
        """Operational read, taken before the analytical connection opens."""
        if acknowledgement not in FILTERS:
            raise ValueError(f"Unknown acknowledgement filter {acknowledgement!r}.")
        return {
            "filter": acknowledgement,
            "now": utc_now(),
            "records": self.opportunity_acknowledgement_records(),
            "resolved": {},
            "counts": None,
        }

    @staticmethod
    def _opportunity_acknowledgement_where(
        db: Any,
        base: str,
        conditions: list[str],
        params: list[Any],
        scope: dict[str, Any],
    ) -> tuple[str, list[Any]]:
        """Resolve acknowledgements against the materialized opportunity rows
        and return the WHERE clause (with its parameters) for every read."""
        conditions = list(conditions)
        params = list(params)
        if scope["records"] or scope["filter"] != "all":
            in_scope = " AND ".join(conditions) if conditions else "TRUE"
            rows = db.execute(
                f"{base} SELECT opportunity_id, resource_id, family, "
                f"COALESCE(({in_scope}), FALSE) FROM opportunity_actionable",
                params,
            ).fetchall()
            resolved = resolve_acknowledgements(
                ((str(row[0]), str(row[1] or ""), str(row[2] or "")) for row in rows),
                scope["records"],
            )
            scope["resolved"] = resolved
            scope["counts"] = acknowledgement_counts(
                (str(row[0]) for row in rows if row[3]), resolved, scope["now"]
            )
            condition, extra = filter_condition(scope["filter"], resolved, scope["now"])
            if condition:
                conditions.append(condition)
                params.extend(extra)
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        return where, params

    def _annotate_opportunity_acknowledgements(
        self, items: list[dict[str, Any]], scope: dict[str, Any]
    ) -> dict[str, Any]:
        resolved = scope["resolved"]
        context = (
            self._opportunity_plan_context(
                record["planBoardId"]
                for record in resolved.values()
                if record.get("planBoardId")
            )
            if items
            else _empty_plan_context()
        )
        for item in items:
            record = resolved.get(str(item["id"]))
            item["acknowledgement"] = (
                public_acknowledgement(record, scope["now"], context["boards"])
                if record
                else None
            )
            item["planPlacement"] = _item_placement(item, record, context)
        return {
            "filter": scope["filter"],
            "currentPlan": _current_plan(context),
            "counts": scope["counts"],
        }

    # -- plan board ------------------------------------------------------------

    def _opportunity_plan_context(self, board_ids: Iterable[str]) -> dict[str, Any]:
        """Board names, VM assignments and bucket labels for the linked boards
        plus the current plan board (the one the plan API resolves a blank
        board id to)."""
        context = _empty_plan_context()
        with self.operational_connect(read_only=True) as db:
            current = self._resolve_rightsizing_board_readonly(db, "") or ""
            wanted = sorted(
                {str(board_id) for board_id in board_ids if board_id}
                | ({current} if current else set())
            )
            context["currentBoardId"] = current
            if not wanted:
                return context
            marks = ", ".join("?" for _ in wanted)
            for row in db.execute(
                f"SELECT id, name, is_primary FROM rightsizing_boards WHERE id IN ({marks})",
                wanted,
            ).fetchall():
                context["boards"][str(row[0])] = {
                    "id": str(row[0]),
                    "name": str(row[1] or ""),
                    "isPrimary": bool(row[2]),
                }
            for row in db.execute(
                "SELECT board_id, vm_key, bucket_key, decision "
                f"FROM rightsizing_plan_assignments WHERE board_id IN ({marks})",
                wanted,
            ).fetchall():
                context["assignments"][(str(row[0]), str(row[1]).lower())] = (
                    str(row[2]),
                    str(row[3] or ""),
                )
            for row in db.execute(
                "SELECT bucket_key, region, sku "
                f"FROM rightsizing_plan_buckets WHERE board_id IN ({marks})",
                wanted,
            ).fetchall():
                context["buckets"][str(row[0])] = (str(row[1] or ""), str(row[2] or ""))
        return context

    def _acknowledgement_plan_board(self, board_id: str) -> str:
        """The board to link: the one named, else the current plan board
        (created as "Default" on a fresh install, as the plan API does)."""
        board_id = str(board_id or "").strip()
        with self.operational_connect(read_only=True) as db:
            if board_id:
                if not db.execute(
                    "SELECT id FROM rightsizing_boards WHERE id = ?", [board_id]
                ).fetchone():
                    raise PlanBoardNotFound(f"Board {board_id!r} does not exist.")
                return board_id
            current = self._resolve_rightsizing_board_readonly(db, "")
        return current or self._ensure_rightsizing_board("")

    # -- reads and writes --------------------------------------------------------

    def opportunity_acknowledgement_detail(self, opportunity_id: str) -> dict[str, Any]:
        listing = self.opportunities(
            opportunity_ids=[opportunity_id],
            include_governance=True,
            acknowledgement="all",
            limit=2,
            offset=0,
        )
        item = next(
            (value for value in listing["items"] if value["id"] == opportunity_id),
            None,
        )
        if item is None:
            raise OpportunityNotFound("The selected opportunity no longer exists.")
        shown = item.get("acknowledgement")
        ids = [opportunity_id]
        if shown and shown["recordedOpportunityId"] not in ids:
            ids.append(shown["recordedOpportunityId"])
        marks = ", ".join("?" for _ in ids)
        with self.operational_connect(read_only=True) as db:
            rows = db.execute(
                f"SELECT {_HISTORY_COLUMNS} FROM opportunity_acknowledgement_history "
                f"WHERE opportunity_id IN ({marks}) "
                "ORDER BY occurred_at DESC LIMIT 200",
                ids,
            ).fetchall()
        return {
            "opportunityId": opportunity_id,
            "acknowledgement": shown,
            "planPlacement": item.get("planPlacement"),
            "currentPlan": listing["acknowledgements"]["currentPlan"],
            "history": [_history(row) for row in rows],
        }

    def set_opportunity_acknowledgement(
        self, opportunity_id: str, **change: Any
    ) -> dict[str, Any]:
        result = self.set_opportunity_acknowledgements([opportunity_id], **change)
        if not result["items"]:
            raise OpportunityNotFound("The selected opportunity no longer exists.")
        return {**result["items"][0], "currentPlan": result["currentPlan"]}

    def set_opportunity_acknowledgements(
        self,
        opportunity_ids: Iterable[str],
        *,
        status: str | None = None,
        snooze_days: int | None = None,
        note: str | None = None,
        plan_action: str = "keep",
        board_id: str = "",
        updated_by: str = "",
    ) -> dict[str, Any]:
        ids = list(
            dict.fromkeys(str(value).strip() for value in opportunity_ids if str(value or "").strip())
        )
        if not ids:
            raise ValueError("Select at least one opportunity.")
        if len(ids) > BULK_LIMIT:
            raise ValueError(f"At most {BULK_LIMIT} opportunities can be updated at once.")
        if status is not None and status not in STATUSES:
            raise ValueError(f"Unknown acknowledgement status {status!r}.")
        if status == "snoozed" and snooze_days not in SNOOZE_DAYS:
            raise ValueError("Snoozing needs snoozeDays of 30 or 60.")
        if plan_action not in PLAN_ACTIONS:
            raise ValueError(f"Unknown plan action {plan_action!r}.")
        note = None if note is None else str(note).strip()
        target_board = (
            self._acknowledgement_plan_board(board_id) if plan_action == "associate" else ""
        )
        now = utc_now()
        listing = self.opportunities(
            opportunity_ids=ids,
            include_governance=True,
            acknowledgement="all",
            limit=BULK_LIMIT * 2,
            offset=0,
        )
        found: dict[str, dict[str, Any]] = {}
        for item in listing["items"]:
            found.setdefault(str(item["id"]), item)
        missing = [opportunity_id for opportunity_id in ids if opportunity_id not in found]
        records = {
            record["opportunityId"]: record
            for record in self.opportunity_acknowledgement_records()
        } if found else {}
        results: list[tuple[dict[str, Any], dict[str, Any] | None, bool]] = []
        writes: list[tuple[dict[str, Any], list[str]]] = []
        for opportunity_id in ids:
            item = found.get(opportunity_id)
            if item is None:
                continue
            shown = item.get("acknowledgement")
            previous = records.get(shown["recordedOpportunityId"]) if shown else None
            state, changes = next_state(
                previous,
                status=status,
                snooze_days=snooze_days,
                note=note,
                plan_action=plan_action,
                board_id=target_board,
                now=now,
            )
            if changes:
                # Written under the id listed now, which also re-keys a
                # record that was matched by resource and family.
                record = {
                    **state,
                    "opportunityId": opportunity_id,
                    "resourceId": str(item.get("resourceId") or "").lower(),
                    "family": str(item.get("family") or ""),
                    "updatedBy": updated_by,
                    "updatedAt": now,
                    "matchedBy": "id",
                }
                writes.append((record, changes))
            else:
                record = (
                    {**previous, "matchedBy": shown["matchedBy"]} if previous and shown else None
                )
            results.append((item, record, bool(changes)))
        if writes:
            with self.operational_connect() as db:
                for record, changes in writes:
                    db.execute(
                        """
                        INSERT INTO opportunity_acknowledgements (
                            opportunity_id, status, snooze_days, snooze_until,
                            note, plan_board_id, resource_id, family,
                            updated_by, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (opportunity_id) DO UPDATE SET
                            status = excluded.status,
                            snooze_days = excluded.snooze_days,
                            snooze_until = excluded.snooze_until,
                            note = excluded.note,
                            plan_board_id = excluded.plan_board_id,
                            resource_id = excluded.resource_id,
                            family = excluded.family,
                            updated_by = excluded.updated_by,
                            updated_at = excluded.updated_at
                        """,
                        [
                            record["opportunityId"], record["status"],
                            record["snoozeDays"], record["snoozeUntil"],
                            record["note"], record["planBoardId"],
                            record["resourceId"], record["family"],
                            record["updatedBy"], record["updatedAt"],
                        ],
                    )
                    db.execute(
                        f"""
                        INSERT INTO opportunity_acknowledgement_history (
                            {_HISTORY_COLUMNS}
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            str(uuid4()), record["opportunityId"], ",".join(changes),
                            record["status"], record["snoozeDays"],
                            record["snoozeUntil"], record["note"],
                            record["planBoardId"], record["updatedBy"],
                            record["updatedAt"],
                        ],
                    )
                db.commit()
        context = self._opportunity_plan_context(
            record["planBoardId"]
            for _, record, _ in results
            if record and record.get("planBoardId")
        ) if results else _empty_plan_context()
        return {
            "items": [
                {
                    "opportunityId": item["id"],
                    "changed": changed,
                    "acknowledgement": (
                        public_acknowledgement(record, now, context["boards"])
                        if record
                        else None
                    ),
                    "planPlacement": _item_placement(item, record, context),
                }
                for item, record, changed in results
            ],
            "missing": missing,
            "updated": sum(1 for _, _, changed in results if changed),
            "currentPlan": _current_plan(context),
        }
