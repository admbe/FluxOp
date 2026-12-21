"""Operational persistence for the virtual-tag editor and configuration transfer.

Export, dry run, atomic apply with a change-set audit record, change-set
rollback, the per-resource override editor, and rule/dimension reordering.
Planning is pure and lives in ``api/virtual_tags_config.py``; this mixin only
loads operational state and writes plans. FluxDatabase composes it next to
``VirtualTagsMixin`` (see api/virtual_tags_store.py).
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
import json
import logging
from typing import Any, Callable, Iterator
from uuid import uuid4

from .virtual_tags_config import (
    DIFF_ENTRY_LIMIT,
    IMPORT_MODES,
    RULE_FIELDS,
    SECTIONS,
    ConfigProblems,
    VirtualTagConfigConflict,
    VirtualTagConfigError,
    _allowed_values,
    allowed_set,
    changes_summary,
    compute_impact,
    export_document,
    normalize_document,
    normalize_override,
    parse_upload,
    plan_entries,
    plan_fingerprint,
    plan_for_response,
    plan_has_changes,
    plan_import,
    plan_summary,
    reference_warnings,
    reordered_priorities,
    rollback_plan,
    state_fingerprint,
    strip_to_fields,
    value_allowed,
)

_logger = logging.getLogger("flux.virtual_tags_config")

_INVENTORY_SQL = """
    SELECT resource.resource_id, resource.name, resource.subscription_id,
           resource.subscription_name, resource.resource_group,
           resource.resource_type, resource.region, resource.tags_json,
           cost.monthly_cost
    FROM resources_current AS resource
    LEFT JOIN (
        SELECT lower(resource_id) AS resource_id, sum(amount) AS monthly_cost
        FROM costs_current WHERE cost_type = 'ActualCost'
        GROUP BY lower(resource_id)
    ) AS cost ON cost.resource_id = lower(resource.resource_id)
"""

_OVERRIDE_UPSERT_SQL = """
    INSERT INTO virtual_tag_overrides (
        resource_id, tag_key, tag_value, source, note, updated_by, updated_at
    ) VALUES (?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT (resource_id, tag_key) DO UPDATE SET
        tag_value = excluded.tag_value,
        source = excluded.source,
        note = excluded.note,
        updated_by = excluded.updated_by,
        updated_at = excluded.updated_at
"""


def _utc_now():
    from .database import utc_now
    return utc_now()


def _json_value(value: Any) -> str:
    from .database import json_value
    return json_value(value)


def _allowed_json(values: list[str] | None) -> str | None:
    if not values:
        return None
    return json.dumps(values, ensure_ascii=False)


def _dimension_allowed(db: Any, tag_key: str) -> list[str] | None:
    """The dimension's allowed list, or None for open vocabulary / unknown key."""
    row = db.execute(
        "SELECT allowed_values FROM virtual_tag_dimensions WHERE lower(dimension_key) = ?",
        [str(tag_key or "").strip().lower()],
    ).fetchone()
    if not row:
        return None
    return _allowed_values(row[0])


def _reject_disallowed(
    problems: ConfigProblems | list[str],
    tag_key: str,
    tag_value: str,
    allowed: list[str] | None,
) -> None:
    """Record the closed-vocabulary violation on a problems collector or list."""
    members = allowed_set(allowed)
    if members is None or not str(tag_value or "").strip():
        return
    if str(tag_value).strip().lower() not in members:
        message = (
            f"Value {str(tag_value).strip()!r} is not in dimension "
            f"{str(tag_key).strip()!r}'s allowed values."
        )
        if isinstance(problems, ConfigProblems):
            problems.error("rules", "", message, "tagValue")
        else:
            problems.append(message)


def _iso(value: Any) -> str | None:
    if not value:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _tags(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@contextmanager
def _atomic(db: Any) -> Iterator[None]:
    """One transaction on either operational backend.

    PostgreSQL connections already commit or roll back as
    ``operational_connect`` exits; the advisory lock serializes concurrent
    configuration writers. The DuckDB development store autocommits every
    statement, so it needs an explicit transaction to be atomic.
    """
    if db.backend == "postgres":
        db.execute("SELECT pg_advisory_xact_lock(hashtext('flux-virtual-tag-config'))")
        yield
        return
    db.execute("BEGIN TRANSACTION")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")


def _rule_snapshot(rule: dict[str, Any], change_set_id: str) -> dict[str, Any]:
    # Same shape save_virtual_tag_rule audits, plus the change set it came from.
    return {
        "name": rule["name"],
        "tagKey": rule["tagKey"],
        "tagValue": str(rule.get("tagValue") or ""),
        "priority": int(rule["priority"]),
        "conditions": rule.get("conditions") or {},
        "effect": str(rule.get("effect") or "include"),
        "status": str(rule.get("status") or "active"),
        "effectiveFrom": rule.get("effectiveFrom"),
        "effectiveTo": rule.get("effectiveTo"),
        "changeSetId": change_set_id,
    }


def _rule_action(before: dict[str, Any] | None, after: dict[str, Any] | None) -> str:
    if before is None:
        return "created"
    if after is None:
        return "deleted"
    others_equal = all(
        json.dumps(before.get(field), sort_keys=True, default=str)
        == json.dumps(after.get(field), sort_keys=True, default=str)
        for field in RULE_FIELDS
        if field != "status"
    )
    if others_equal and before.get("status") != after.get("status"):
        return "activated" if after.get("status") == "active" else "deactivated"
    return "updated"


class VirtualTagConfigMixin:
    """Editor writes and configuration transfer. Requires host to provide ``operational_connect`` and ``connect``."""

    # -- state ---------------------------------------------------------------

    def _virtual_tag_config_state(self, db: Any) -> dict[str, list[dict[str, Any]]]:
        dimensions = [
            {
                "key": row[0],
                "name": row[1] or row[0],
                "description": row[2] or "",
                "status": row[3] or "active",
                "position": int(row[4] or 0),
                "allowedValues": _allowed_values(row[5]),
                "version": int(row[6] or 0),
                "updatedBy": row[7] or "",
                "updatedAt": _iso(row[8]),
            }
            for row in db.execute(
                "SELECT dimension_key, name, description, status, COALESCE(position, 0), "
                "allowed_values, version, updated_by, updated_at FROM virtual_tag_dimensions"
            ).fetchall()
        ]
        rules = [
            {
                "ruleId": row[0],
                "name": row[1],
                "tagKey": row[2],
                "tagValue": row[3] or "",
                "priority": int(row[4]),
                "conditions": json.loads(row[5] or "{}"),
                "effect": row[6] or "include",
                "status": row[7] or "active",
                "effectiveFrom": _iso(row[8]),
                "effectiveTo": _iso(row[9]),
                "version": int(row[10] or 0),
                "updatedBy": row[11] or "",
                "updatedAt": _iso(row[12]),
            }
            for row in db.execute(
                "SELECT rule_id, name, tag_key, tag_value, priority, conditions_json, "
                "effect, status, effective_from, effective_to, version, updated_by, "
                "updated_at FROM virtual_tag_rules"
            ).fetchall()
        ]
        # Resource IDs are case-insensitive. Rows written outside the API can
        # be mixed-case, and an older write may have left a differently-cased
        # copy of one override. Present each override once, under the
        # lower-cased ID, as the copy evaluation applies (manual over
        # imported, then the most recent). The next write removes the copies.
        effective: dict[tuple[str, str], tuple[tuple[bool, str], dict[str, Any]]] = {}
        for row in db.execute(
            "SELECT resource_id, tag_key, tag_value, source, note, updated_by, "
            "updated_at FROM virtual_tag_overrides"
        ).fetchall():
            item = {
                "resourceId": str(row[0]).lower(),
                "tagKey": row[1],
                "tagValue": row[2],
                "source": row[3] or "manual",
                "note": row[4] or "",
                "updatedBy": row[5] or "",
                "updatedAt": _iso(row[6]),
            }
            key = (item["resourceId"], item["tagKey"])
            rank = (item["source"] == "manual", item["updatedAt"] or "")
            if key not in effective or rank >= effective[key][0]:
                effective[key] = (rank, item)
        overrides = [entry[1] for entry in effective.values()]
        return {"dimensions": dimensions, "rules": rules, "overrides": overrides}

    def _virtual_tag_inventory(self) -> list[dict[str, Any]] | None:
        """Current inventory for impact counts, or None when unavailable."""
        try:
            with self.connect(read_only=True) as db:  # type: ignore[attr-defined]
                rows = db.execute(_INVENTORY_SQL).fetchall()
        except Exception as error:  # noqa: BLE001 - impact is advisory; a plan is valid without inventory
            _logger.warning("virtual-tag impact inventory unavailable: %s", error)
            return None
        return [
            {
                "resourceId": row[0],
                "name": row[1] or "",
                "subscriptionId": row[2] or "",
                "subscriptionName": row[3] or "",
                "resourceGroup": row[4] or "",
                "resourceType": row[5] or "",
                "region": row[6] or "",
                "tags": _tags(row[7]),
                # None when the resource has no cost rows: unknown, not $0.
                "monthlyCost": float(row[8]) if row[8] is not None else None,
            }
            for row in rows
        ]

    def _virtual_tag_resource_labels(self, resource_ids: list[str]) -> dict[str, dict[str, str]] | None:
        if not resource_ids:
            return {}
        lowered = sorted({item.lower() for item in resource_ids})
        placeholders = ", ".join("?" for _ in lowered)
        try:
            with self.connect(read_only=True) as db:  # type: ignore[attr-defined]
                rows = db.execute(
                    "SELECT lower(resource_id), name, resource_group FROM resources_current "
                    f"WHERE lower(resource_id) IN ({placeholders})",
                    lowered,
                ).fetchall()
        except Exception as error:  # noqa: BLE001 - names are a convenience; the override list stands alone
            _logger.warning("virtual-tag override resource names unavailable: %s", error)
            return None
        return {row[0]: {"name": row[1] or "", "resourceGroup": row[2] or ""} for row in rows}

    # -- export / dry run / apply ----------------------------------------------

    def virtual_tag_config_document(
        self, sections: list[str] | tuple[str, ...] = SECTIONS, *, actor: str = ""
    ) -> dict[str, Any]:
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            state = self._virtual_tag_config_state(db)
        return export_document(
            state,
            sections=list(sections),
            exported_by=actor,
            exported_at=_utc_now().isoformat(timespec="seconds"),
        )

    def virtual_tag_config_dry_run(
        self, content: bytes, *, fmt: str, mode: str, source_name: str = ""
    ) -> dict[str, Any]:
        """Validate an upload and describe what applying it would change.

        Read-only: operational state is only read, never written.
        """
        problems = ConfigProblems()
        response: dict[str, Any] = {
            "valid": False,
            "hasChanges": False,
            "format": fmt,
            "mode": mode,
            "sourceName": source_name,
            "sections": [],
            "summary": {},
            "diff": {},
            "impact": None,
            "baseFingerprint": None,
            "planFingerprint": None,
        }
        if mode not in IMPORT_MODES:
            problems.error("file", "mode", "mode must be merge or replace.")
            response.update(problems.as_dict())
            return response
        raw = parse_upload(content, fmt, problems)
        document = normalize_document(raw, problems) if raw is not None else None
        if document is not None:
            response["sections"] = document["sections"]
        if document is None or problems.error_count:
            response.update(problems.as_dict())
            return response
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            state = self._virtual_tag_config_state(db)
        plan = plan_import(state, document, mode=mode, problems=problems)
        reference_warnings(state, document, plan, problems)
        response["summary"] = plan_summary(plan)
        if not problems.error_count:
            response["impact"] = compute_impact(
                state, plan, self._virtual_tag_inventory(), _utc_now().date()
            )
            response.update(
                valid=True,
                hasChanges=plan_has_changes(plan),
                baseFingerprint=state_fingerprint(state, document["sections"]),
                planFingerprint=plan_fingerprint(document, mode),
            )
        response["diff"] = plan_for_response(plan)
        response.update(problems.as_dict())
        return response

    def apply_virtual_tag_config(
        self,
        content: bytes,
        *,
        fmt: str,
        mode: str,
        source_name: str,
        actor: str,
        base_fingerprint: str,
        expected_plan_fingerprint: str,
    ) -> dict[str, Any]:
        """Apply exactly what the dry run showed, atomically, or nothing."""
        if mode not in IMPORT_MODES:
            raise VirtualTagConfigError("mode must be merge or replace.")
        if not base_fingerprint or not expected_plan_fingerprint:
            raise VirtualTagConfigError(
                "Run the dry run first: apply needs its baseFingerprint and planFingerprint."
            )
        problems = ConfigProblems()
        raw = parse_upload(content, fmt, problems)
        document = normalize_document(raw, problems) if raw is not None else None
        if document is None or problems.error_count:
            raise VirtualTagConfigError(
                "The file did not pass validation. Run the dry run to see the problems.", problems
            )
        if plan_fingerprint(document, mode) != expected_plan_fingerprint:
            raise VirtualTagConfigConflict(
                "The file or mode differs from the dry run. Run the dry run again."
            )
        return self._commit_virtual_tag_document(
            document,
            mode=mode,
            kind="import",
            source_name=source_name,
            source_format=fmt,
            actor=actor,
            base_fingerprint=base_fingerprint,
        )

    def _commit_virtual_tag_document(
        self,
        document: dict[str, Any],
        *,
        mode: str,
        kind: str,
        source_name: str,
        source_format: str,
        actor: str,
        base_fingerprint: str | None,
    ) -> dict[str, Any]:
        problems = ConfigProblems()
        now = _utc_now()
        change_set_id = str(uuid4())
        outcome: dict[str, Any] = {"applied": False, "summary": {}, "conflict": False}
        with self.operational_connect() as db:  # type: ignore[attr-defined]
            with _atomic(db):
                # State, fingerprint check, plan and writes share one
                # transaction, so a concurrent edit cannot slip in between.
                state = self._virtual_tag_config_state(db)
                if base_fingerprint is not None and (
                    state_fingerprint(state, document["sections"]) != base_fingerprint
                ):
                    outcome["conflict"] = True
                else:
                    plan = plan_import(state, document, mode=mode, problems=problems)
                    outcome["summary"] = plan_summary(plan)
                    entries = [] if problems.error_count else plan_entries(plan)
                    if entries:
                        changes = self._write_virtual_tag_changes(
                            db, entries, actor=actor, now=now, change_set_id=change_set_id
                        )
                        self._record_virtual_tag_change_set(
                            db,
                            change_set_id=change_set_id,
                            kind=kind,
                            mode=mode,
                            source_name=source_name,
                            source_format=source_format,
                            summary=outcome["summary"],
                            changes=changes,
                            base_fingerprint=base_fingerprint or "",
                            actor=actor,
                            now=now,
                        )
                        outcome["applied"] = True
        if outcome["conflict"]:
            raise VirtualTagConfigConflict(
                "Virtual-tag configuration changed since the dry run. Run the dry run again."
            )
        if problems.error_count:
            raise VirtualTagConfigError(
                "The change is not valid against the current configuration.", problems
            )
        return {
            "applied": outcome["applied"],
            "changeSetId": change_set_id if outcome["applied"] else None,
            "summary": outcome["summary"],
            "actor": actor,
            "appliedAt": now.isoformat(),
        }

    def _commit_virtual_tag_entries(
        self,
        build: Callable[[dict[str, list[dict[str, Any]]]], dict[str, Any]],
        *,
        kind: str,
        source_name: str,
        actor: str,
    ) -> dict[str, Any]:
        """Write editor-built entries (reorders, single override edits) as a change set."""
        now = _utc_now()
        change_set_id = str(uuid4())
        outcome: dict[str, Any] = {}
        with self.operational_connect() as db:  # type: ignore[attr-defined]
            with _atomic(db):
                built = build(self._virtual_tag_config_state(db))
                outcome.update(error=built.get("error", ""), missing=built.get("missing", ""))
                entries = built.get("entries") or []
                if entries and not outcome["error"] and not outcome["missing"]:
                    records = self._write_virtual_tag_changes(
                        db, entries, actor=actor, now=now, change_set_id=change_set_id
                    )
                    outcome["summary"] = changes_summary(records)
                    self._record_virtual_tag_change_set(
                        db,
                        change_set_id=change_set_id,
                        kind=kind,
                        mode="",
                        source_name=source_name,
                        source_format="",
                        summary=outcome["summary"],
                        changes=records,
                        base_fingerprint="",
                        actor=actor,
                        now=now,
                    )
        if outcome["missing"]:
            raise LookupError(outcome["missing"])
        if outcome["error"]:
            raise VirtualTagConfigError(outcome["error"])
        applied = "summary" in outcome
        return {
            "applied": applied,
            "changeSetId": change_set_id if applied else None,
            "summary": outcome.get("summary", {}),
            "actor": actor,
            "appliedAt": now.isoformat(),
        }

    # -- writers ---------------------------------------------------------------

    def _write_virtual_tag_changes(
        self,
        db: Any,
        entries: list[dict[str, Any]],
        *,
        actor: str,
        now: Any,
        change_set_id: str,
    ) -> list[dict[str, Any]]:
        """Write entries inside the caller's transaction; return the change records."""
        records: list[dict[str, Any]] = []
        override_upserts: list[list[Any]] = []
        override_deletes: list[list[Any]] = []
        for entry in entries:
            entity, before, after = entry["entity"], entry["before"], entry["after"]
            if entity == "dimension":
                self._write_virtual_tag_dimension(db, before, after, actor, now)
            elif entity == "rule":
                after = self._write_virtual_tag_rule(db, before, after, actor, now, change_set_id)
            elif after is None:
                override_deletes.append([str(before["resourceId"]).lower(), before["tagKey"]])
            else:
                # Every override write stores the lower-cased resource ID.
                after = {**after, "resourceId": str(after["resourceId"]).lower()}
                override_upserts.append(
                    [
                        after["resourceId"], after["tagKey"], after["tagValue"],
                        after["source"], after["note"], actor, now,
                    ]
                )
            records.append({"entity": entity, "before": before, "after": after})
        if override_deletes:
            # Case-insensitive: removes every differently-cased copy too.
            db.executemany(
                "DELETE FROM virtual_tag_overrides WHERE lower(resource_id) = ? AND tag_key = ?",
                override_deletes,
            )
        if override_upserts:
            written = {(row[0], row[1]) for row in override_upserts}
            copies = [
                [row[0], row[1]]
                for row in db.execute(
                    "SELECT resource_id, tag_key FROM virtual_tag_overrides "
                    "WHERE resource_id <> lower(resource_id)"
                ).fetchall()
                if (str(row[0]).lower(), row[1]) in written
            ]
            if copies:
                db.executemany(
                    "DELETE FROM virtual_tag_overrides WHERE resource_id = ? AND tag_key = ?",
                    copies,
                )
            db.executemany(_OVERRIDE_UPSERT_SQL, override_upserts)
        return records

    @staticmethod
    def _write_virtual_tag_dimension(
        db: Any, before: dict[str, Any] | None, after: dict[str, Any] | None, actor: str, now: Any
    ) -> None:
        if before is None:
            db.execute(
                "INSERT INTO virtual_tag_dimensions (dimension_key, name, description, "
                "status, position, allowed_values, version, updated_by, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)",
                [
                    after["key"], after["name"], after["description"], after["status"],
                    int(after.get("position") or 0), _allowed_json(after.get("allowedValues")),
                    actor, now,
                ],
            )
        elif after is None:
            db.execute(
                "DELETE FROM virtual_tag_dimensions WHERE dimension_key = ?", [before["key"]]
            )
        else:
            db.execute(
                "UPDATE virtual_tag_dimensions SET name = ?, description = ?, status = ?, "
                "position = ?, allowed_values = ?, version = version + 1, updated_by = ?, updated_at = ? "
                "WHERE dimension_key = ?",
                [
                    after["name"], after["description"], after["status"],
                    int(after.get("position") or 0), _allowed_json(after.get("allowedValues")),
                    actor, now, before["key"],
                ],
            )

    @staticmethod
    def _write_virtual_tag_rule(
        db: Any,
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
        actor: str,
        now: Any,
        change_set_id: str,
    ) -> dict[str, Any] | None:
        """Versioned rule write with a virtual_tag_rule_audit row, like the editor's save."""
        if before is None:
            rule_id = str(after.get("ruleId") or uuid4())
            after = {**after, "ruleId": rule_id}
            # A rule restored by rollback keeps counting from its audit history.
            previous = db.execute(
                "SELECT COALESCE(max(version), 0) FROM virtual_tag_rule_audit WHERE rule_id = ?",
                [rule_id],
            ).fetchone()
            version = int(previous[0] or 0) + 1 if previous else 1
            db.execute(
                """
                INSERT INTO virtual_tag_rules (
                    rule_id, name, tag_key, tag_value, priority, conditions_json,
                    effect, status, effective_from, effective_to, version,
                    updated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    rule_id, after["name"], after["tagKey"], str(after.get("tagValue") or ""),
                    int(after["priority"]), _json_value(after.get("conditions") or {}),
                    after["effect"], after["status"], after.get("effectiveFrom"),
                    after.get("effectiveTo"), version, actor, now,
                ],
            )
            subject = after
        else:
            rule_id = str(before["ruleId"])
            row = db.execute(
                "SELECT version FROM virtual_tag_rules WHERE rule_id = ?", [rule_id]
            ).fetchone()
            version = (int(row[0]) if row else 0) + 1
            if after is None:
                db.execute("DELETE FROM virtual_tag_rules WHERE rule_id = ?", [rule_id])
                subject = before
            else:
                db.execute(
                    """
                    UPDATE virtual_tag_rules
                    SET name = ?, tag_key = ?, tag_value = ?, priority = ?,
                        conditions_json = ?, effect = ?, status = ?, effective_from = ?,
                        effective_to = ?, version = ?, updated_by = ?, updated_at = ?
                    WHERE rule_id = ?
                    """,
                    [
                        after["name"], after["tagKey"], str(after.get("tagValue") or ""),
                        int(after["priority"]), _json_value(after.get("conditions") or {}),
                        after["effect"], after["status"], after.get("effectiveFrom"),
                        after.get("effectiveTo"), version, actor, now, rule_id,
                    ],
                )
                subject = after
        db.execute(
            "INSERT INTO virtual_tag_rule_audit (rule_id, version, action, snapshot_json, "
            "actor, occurred_at) VALUES (?, ?, ?, ?, ?, ?)",
            [
                rule_id, version, _rule_action(before, after),
                _json_value(_rule_snapshot(subject, change_set_id)), actor, now,
            ],
        )
        return after

    @staticmethod
    def _record_virtual_tag_change_set(
        db: Any,
        *,
        change_set_id: str,
        kind: str,
        mode: str,
        source_name: str,
        source_format: str,
        summary: dict[str, Any],
        changes: list[dict[str, Any]],
        base_fingerprint: str,
        actor: str,
        now: Any,
        rollback_of: str = "",
    ) -> None:
        db.execute(
            "INSERT INTO virtual_tag_change_sets (change_set_id, kind, status, source_name, "
            "source_format, mode, summary_json, changes_json, base_fingerprint, actor, "
            "created_at, rollback_of, rolled_back_by) "
            "VALUES (?, ?, 'applied', ?, ?, ?, ?, ?, ?, ?, ?, ?, '')",
            [
                change_set_id, kind, (source_name or "")[:260], source_format, mode,
                _json_value(summary), _json_value(changes), base_fingerprint, actor, now,
                rollback_of,
            ],
        )

    # -- history and rollback ----------------------------------------------------

    def virtual_tag_change_sets(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            rows = db.execute(
                "SELECT change_set_id, kind, status, source_name, source_format, mode, "
                "summary_json, actor, created_at, rollback_of, rolled_back_by, rolled_back_at "
                "FROM virtual_tag_change_sets ORDER BY created_at DESC LIMIT ?",
                [int(limit)],
            ).fetchall()
        return [
            {
                "changeSetId": row[0],
                "kind": row[1],
                "status": row[2],
                "sourceName": row[3] or "",
                "sourceFormat": row[4] or "",
                "mode": row[5] or "",
                "summary": json.loads(row[6] or "{}"),
                "actor": row[7] or "",
                "createdAt": _iso(row[8]),
                "rollbackOf": row[9] or "",
                "rolledBackBy": row[10] or "",
                "rolledBackAt": _iso(row[11]),
            }
            for row in rows
        ]

    def rollback_virtual_tag_change_set(
        self,
        change_set_id: str,
        actor: str,
        *,
        dry_run: bool = False,
        allow_partial: bool = False,
    ) -> dict[str, Any]:
        """Restore the state a change set replaced.

        Items edited after the change set are conflicts and are never
        overwritten. Without ``allow_partial`` any conflict rolls back
        nothing; with it, the non-conflicting items are restored. The
        rollback is itself recorded as a change set.
        """
        now = _utc_now()
        rollback_id = str(uuid4())
        outcome: dict[str, Any] = {"restored": 0}
        with self.operational_connect(read_only=dry_run) as db:  # type: ignore[attr-defined]
            with nullcontext() if dry_run else _atomic(db):
                row = db.execute(
                    "SELECT status, changes_json, source_name, kind "
                    "FROM virtual_tag_change_sets WHERE change_set_id = ?",
                    [change_set_id],
                ).fetchone()
                if row is None:
                    outcome["missing"] = True
                elif row[0] == "rolled_back":
                    outcome["already"] = True
                else:
                    changes = json.loads(row[1] or "[]")
                    restorable, conflicts = rollback_plan(
                        self._virtual_tag_config_state(db), changes
                    )
                    outcome.update(
                        total=len(changes), restorable=len(restorable), conflicts=conflicts
                    )
                    if not dry_run and restorable and (allow_partial or not conflicts):
                        inverse = [
                            {"entity": change["entity"], "before": change["after"], "after": change["before"]}
                            for change in reversed(restorable)
                        ]
                        records = self._write_virtual_tag_changes(
                            db, inverse, actor=actor, now=now, change_set_id=rollback_id
                        )
                        self._record_virtual_tag_change_set(
                            db,
                            change_set_id=rollback_id,
                            kind="rollback",
                            mode="",
                            source_name=f"Rollback of {row[2] or row[3]}",
                            source_format="",
                            summary=changes_summary(records),
                            changes=records,
                            base_fingerprint="",
                            actor=actor,
                            now=now,
                            rollback_of=change_set_id,
                        )
                        db.execute(
                            "UPDATE virtual_tag_change_sets SET status = 'rolled_back', "
                            "rolled_back_by = ?, rolled_back_at = ? WHERE change_set_id = ?",
                            [actor, now, change_set_id],
                        )
                        outcome["restored"] = len(records)
        if outcome.get("missing"):
            raise LookupError("Unknown change set.")
        if outcome.get("already"):
            raise VirtualTagConfigConflict("This change set was already rolled back.")
        conflicts = outcome["conflicts"]
        result: dict[str, Any] = {
            "changeSetId": change_set_id,
            "dryRun": dry_run,
            "total": outcome["total"],
            "restorable": outcome["restorable"],
            "conflictCount": len(conflicts),
            "conflicts": conflicts[:DIFF_ENTRY_LIMIT],
        }
        if dry_run:
            return result
        if conflicts and not allow_partial:
            raise VirtualTagConfigConflict(
                f"{len(conflicts)} item(s) changed after this change set was applied; nothing was rolled back.",
                conflicts[:DIFF_ENTRY_LIMIT],
            )
        result.update(
            restored=outcome["restored"],
            rollbackChangeSetId=rollback_id if outcome["restored"] else None,
            actor=actor,
            rolledBackAt=now.isoformat(),
        )
        return result

    # -- override editor ------------------------------------------------------------

    def virtual_tag_overrides_page(
        self,
        *,
        search: str = "",
        tag_key: str = "",
        source: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        needle = search.strip().lower()
        if needle:
            clauses.append(
                "(strpos(lower(resource_id), ?) > 0 OR strpos(lower(tag_value), ?) > 0 "
                "OR strpos(lower(note), ?) > 0)"
            )
            params.extend([needle, needle, needle])
        if tag_key.strip():
            clauses.append("lower(tag_key) = ?")
            params.append(tag_key.strip().lower())
        if source.strip():
            clauses.append("source = ?")
            params.append(source.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            total = db.execute(
                f"SELECT count(*) FROM virtual_tag_overrides {where}", params
            ).fetchone()[0]
            rows = db.execute(
                "SELECT resource_id, tag_key, tag_value, source, note, updated_by, updated_at "
                f"FROM virtual_tag_overrides {where} ORDER BY resource_id, tag_key "
                "LIMIT ? OFFSET ?",
                [*params, int(limit), int(offset)],
            ).fetchall()
        labels = self._virtual_tag_resource_labels([str(row[0]) for row in rows])
        items = []
        for row in rows:
            label = (labels or {}).get(str(row[0]).lower())
            items.append(
                {
                    "resourceId": row[0],
                    "tagKey": row[1],
                    "tagValue": row[2],
                    "source": row[3] or "manual",
                    "note": row[4] or "",
                    "updatedBy": row[5] or "",
                    "updatedAt": _iso(row[6]),
                    "resourceName": label["name"] if label else "",
                    "resourceGroup": label["resourceGroup"] if label else "",
                    "inInventory": None if labels is None else label is not None,
                }
            )
        return {"items": items, "total": int(total or 0), "limit": int(limit), "offset": int(offset)}

    def save_virtual_tag_override(self, payload: dict[str, Any], actor: str) -> dict[str, Any]:
        problems = ConfigProblems()
        item = normalize_override(payload if isinstance(payload, dict) else {}, "override", problems)
        if item is None:
            raise VirtualTagConfigError(
                " ".join(problem["message"] for problem in problems.errors), problems
            )
        item["_location"] = "override"
        with self.operational_connect(read_only=True) as db:  # type: ignore[attr-defined]
            # Single-editor writes bypass the import planner, so the
            # closed-vocabulary gate runs here against live state.
            allowed = _dimension_allowed(db, item["tagKey"])
        members = allowed_set(allowed)
        if members is not None and item["tagValue"].strip().lower() not in members:
            problems.error(
                "overrides", "override",
                f"Value {item['tagValue'].strip()!r} is not in dimension "
                f"{item['tagKey'].strip()!r}'s allowed values.",
                "tagValue",
            )
            raise VirtualTagConfigError(
                " ".join(problem["message"] for problem in problems.errors), problems
            )
        return self._commit_virtual_tag_document(
            {"sections": ["overrides"], "overrides": [item]},
            mode="merge",
            kind="override",
            source_name="Override editor",
            source_format="",
            actor=actor,
            base_fingerprint=None,
        )

    def delete_virtual_tag_override(self, resource_id: str, tag_key: str, actor: str) -> dict[str, Any]:
        wanted = (resource_id.strip().lower(), tag_key.strip())

        def build(state: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
            for item in state["overrides"]:
                if (str(item["resourceId"]).lower(), item["tagKey"]) == wanted:
                    before = strip_to_fields("overrides", item)
                    return {"entries": [{"entity": "override", "before": before, "after": None}]}
            return {"missing": "Unknown override."}

        return self._commit_virtual_tag_entries(
            build, kind="override", source_name="Override editor", actor=actor
        )

    # -- ordering -------------------------------------------------------------------

    def reorder_virtual_tag_rules(self, tag_key: str, rule_ids: list[str], actor: str) -> dict[str, Any]:
        """Set one dimension's rule precedence (first = wins) by rewriting priorities."""
        key = str(tag_key or "").strip()
        if not key:
            raise VirtualTagConfigError("tagKey is required.")
        if (
            not isinstance(rule_ids, list)
            or not rule_ids
            or not all(isinstance(item, str) and item for item in rule_ids)
        ):
            raise VirtualTagConfigError("ruleIds must be a non-empty list of rule IDs.")
        if len(set(rule_ids)) != len(rule_ids):
            raise VirtualTagConfigError("ruleIds must not repeat.")

        def build(state: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
            scoped = {
                str(rule["ruleId"]): rule
                for rule in state["rules"]
                if str(rule["tagKey"]).strip().lower() == key.lower()
            }
            if not scoped:
                return {"missing": f"Dimension {key!r} has no rules."}
            if set(scoped) != set(rule_ids):
                return {"error": f"ruleIds must list every rule for dimension {key!r} exactly once."}
            ordered = [scoped[rule_id] for rule_id in rule_ids]
            entries = []
            for rule, priority in zip(ordered, reordered_priorities(ordered)):
                if int(rule["priority"]) != priority:
                    before = strip_to_fields("rules", rule)
                    entries.append(
                        {"entity": "rule", "before": before, "after": {**before, "priority": priority}}
                    )
            return {"entries": entries}

        return self._commit_virtual_tag_entries(
            build, kind="reorder", source_name=f"Rule order for {key}", actor=actor
        )

    def reorder_virtual_tag_dimensions(self, keys: list[str], actor: str) -> dict[str, Any]:
        """Set the display order of every registered dimension."""
        if not isinstance(keys, list) or not keys or not all(isinstance(item, str) and item.strip() for item in keys):
            raise VirtualTagConfigError("keys must be a non-empty list of dimension keys.")
        lowered = [item.strip().lower() for item in keys]
        if len(set(lowered)) != len(lowered):
            raise VirtualTagConfigError("keys must not repeat.")

        def build(state: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
            registered = {str(item["key"]).lower(): item for item in state["dimensions"]}
            if set(lowered) != set(registered):
                return {"error": "keys must list every registered dimension exactly once."}
            entries = []
            for position, lowered_key in enumerate(lowered, start=1):
                item = registered[lowered_key]
                if int(item["position"]) != position:
                    before = strip_to_fields("dimensions", item)
                    entries.append(
                        {"entity": "dimension", "before": before, "after": {**before, "position": position}}
                    )
            return {"entries": entries}

        return self._commit_virtual_tag_entries(
            build, kind="reorder", source_name="Dimension order", actor=actor
        )
