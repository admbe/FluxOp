"""Estate map: every VM, host pool, storage account, SQL registration, Log
Analytics workspace and external traffic group in one precomputed graph.

Contract: docs/ESTATE-MAP.md §2. The map is built once per (tenant, active
knowledge generation, analytics publication) from a handful of set-based
reads and kept in a small in-process LRU. Scope is applied per request on
the cached build, so a result is never cached per user and one caller's
scope never leaks into another's answer.

Sources, all bulk:

- knowledge store: node entities, disks and NICs (folded into their VM by
  ``ATTACHED_TO``), ``MEMBER_OF`` / ``USES`` / ``TALKS_TO`` / ``CLASSIFIED_AS``
  / ``TARGETS`` assertions, flow evidence summaries (flows, bytes, ports, last
  seen), and the recommendation entities the recommendations adapter wrote.
- analytical database: ``resources_current`` (tags for env, power state,
  subscription names), ``daily_cost_history`` (amortized cost over the latest
  30 billed days), the latest storage-audit run.
- AVD estate service: the shared (unattributed) list, computed off the hot
  path because it takes seconds on the production estate.

Recommendation counts come from the recommendation entities of the active
generation rather than ``database.opportunities``: they are the same
opportunities (the adapter copies ``lifecycleStatus``, ``savingsCounted`` and
``estimatedMonthlySavings`` from that call) and the paginated call takes
~13 s on the production snapshot, far over the build budget.
"""
from __future__ import annotations

from collections import OrderedDict, defaultdict
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Iterable

from .authorization import Scope
from .identity import normalize_arm_id
from .store import KnowledgeStore

_logger = logging.getLogger(__name__)

MAX_NODES = 3000
MAX_EDGES = 15000
COST_DAYS = 30
CACHE_SIZE = 2
# Direct mode (dev) has no publication to key on: rebuild after this long.
DIRECT_TTL_SECONDS = 300.0
# How long a build waits for the AVD shared list before answering without
# the ``unattributed`` flag. The list is added to the cached build when it
# arrives, so a later request carries it.
AVD_WAIT_SECONDS = float(os.getenv("FLUX_ESTATE_MAP_AVD_WAIT_SECONDS", "0.5") or 0.5)

NODE_KINDS = ("vm", "host_pool", "storage_account", "sql_vm_registration", "log_workspace", "external")
_FOLDED = {"disk": "disks", "nic": "nics"}
_EDGE_KINDS = {"MEMBER_OF": "member_of", "USES": "uses", "TALKS_TO": "talks_to"}
_MEMBERSHIP = ("member_of", "uses")
_PREDICATES = ("ATTACHED_TO", "MEMBER_OF", "USES", "TALKS_TO", "CLASSIFIED_AS", "TARGETS")
_NODE_TYPES = {
    "vm": "microsoft.compute/virtualmachines",
    "host_pool": "microsoft.desktopvirtualization/hostpools",
    "storage_account": "microsoft.storage/storageaccounts",
    "sql_vm_registration": "microsoft.sqlvirtualmachine/sqlvirtualmachines",
    "log_workspace": "microsoft.operationalinsights/workspaces",
}
_POWER_OFF = {"deallocated", "stopped"}
_ENV_TAGS = ("environment", "env")
_ENV_ALIASES = {"production": "prod", "development": "dev"}
_ENV_PREFIXES = (("prod-", "prod"), ("dev-", "dev"), ("shd-", "shared"), ("shared-", "shared"))
AVD_PENDING_WARNING = "AVD attribution is still being computed; the unattributed flag appears on a later load."


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _int(value: Any) -> int | None:
    try:
        return None if value is None or value == "" else int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def env_from(tags: dict[str, Any], subscription_name: str) -> str:
    """Tag ``environment``/``env`` (any case) on the resource, else the subscription name prefix."""
    lowered = {str(key).strip().lower(): value for key, value in (tags or {}).items()}
    for key in _ENV_TAGS:
        value = str(lowered.get(key) or "").strip().lower()
        if value:
            return _ENV_ALIASES.get(value, value)
    name = str(subscription_name or "").strip().lower()
    for prefix, env in _ENV_PREFIXES:
        if name.startswith(prefix):
            return env
    return ""


def default_unattributed(database: Any) -> tuple[set[str], list[str]]:
    """Resource ids in the AVD estate service's shared (unattributed) list."""
    from .. import avd_estate
    from ..avd_report import AvdFilters

    estate = avd_estate.build_estate(database, AvdFilters.parse(days=COST_DAYS))
    if estate.get("status") not in (None, "ok"):
        return set(), [f"AVD attribution unavailable: {estate.get('message') or estate.get('status')}; no unattributed flags."]
    rows = estate.get("shared") or []
    ids = {normalize_arm_id(row.get("resourceId")) for row in rows if row.get("resourceId")}
    warnings = []
    total = int(estate.get("sharedTotal") or len(rows))
    if total > len(rows):
        warnings.append(f"The AVD shared list names {len(rows)} of {total} unattributed resources; only those are flagged.")
    return ids, warnings


class _Build:
    """One unscoped estate map, shared by every caller until the key changes."""

    def __init__(self, key: tuple[str, str, str], analytics_key: str) -> None:
        self.key = key
        self.analytics_key = analytics_key
        self.created = time.monotonic()
        self.generation_id = key[1]
        self.publication_id = ""
        self.built_at = _now()
        self.flow_days = 30
        self.nodes: list[dict[str, Any]] = []
        self.subscription: dict[str, str | None] = {}   # node id -> lower subscription; None = always visible
        self.edges: list[dict[str, Any]] = []
        self.warnings: list[str] = []
        self.avd_pending = False
        self.avd_job: _AvdJob | None = None
        self.build_seconds = 0.0


class _AvdJob:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.ids: set[str] = set()
        self.warnings: list[str] = []


class EstateMap:
    """Builder, cache and per-request scope filter for the estate map."""

    def __init__(
        self,
        store: KnowledgeStore,
        database: Any,
        *,
        tenant_id: str,
        unattributed: Callable[[Any], tuple[set[str], list[str]]] | None = default_unattributed,
        avd_wait_seconds: float = AVD_WAIT_SECONDS,
    ) -> None:
        self.store = store
        self.database = database
        self.tenant_id = tenant_id
        self.unattributed = unattributed
        self.avd_wait_seconds = avd_wait_seconds
        self._cache: OrderedDict[tuple[str, str, str], _Build] = OrderedDict()
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._avd_jobs: OrderedDict[str, _AvdJob] = OrderedDict()
        self.builds = 0  # how many cache misses were built (tests, diagnostics)

    # --- cache ----------------------------------------------------------------

    def _analytics_key(self) -> str:
        path = getattr(self.database, "read_snapshot_path", None)
        return f"snapshot:{os.path.basename(str(path))}" if path else "direct"

    def get(self, scope: Scope) -> dict[str, Any]:
        build = self.build()
        job = build.avd_job
        if build.avd_pending and job is not None and job.done.is_set():
            # The AVD list arrived after the build answered: add it now.
            with self._lock:
                if build.avd_pending:
                    self._apply_avd(build, job)
        return self._scoped(build, scope)

    def build(self) -> _Build:
        generation = self.store.active_generation(self.tenant_id)
        analytics_key = self._analytics_key()
        key = (self.tenant_id, generation.generation_id if generation else "", analytics_key)
        hit = self._cached(key)
        if hit is not None:
            return hit
        with self._build_lock:
            hit = self._cached(key)  # another request may have built it meanwhile
            if hit is not None:
                return hit
            build = self._build(key, analytics_key, generation)
            with self._lock:
                self._cache[key] = build
                self._cache.move_to_end(key)
                while len(self._cache) > CACHE_SIZE:
                    self._cache.popitem(last=False)
            self.builds += 1
            return build

    def _cached(self, key: tuple[str, str, str]) -> _Build | None:
        with self._lock:
            build = self._cache.get(key)
            if build is None:
                return None
            if key[2] == "direct" and time.monotonic() - build.created > DIRECT_TTL_SECONDS:
                self._cache.pop(key, None)
                return None
            self._cache.move_to_end(key)
            return build

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    # --- build ----------------------------------------------------------------

    def _build(self, key: tuple[str, str, str], analytics_key: str, generation: Any) -> _Build:
        started = time.perf_counter()
        build = _Build(key, analytics_key)
        avd_job = self._avd_start(analytics_key)
        if generation is None:
            build.warnings.append("The knowledge service has no active generation yet; the estate map is empty.")
            build.build_seconds = time.perf_counter() - started
            return build
        build.publication_id = generation.publication_id
        known_at = self.store.known_at_for_active(self.tenant_id)
        flows_complete = any(
            isinstance(item, dict) and item.get("adapter") == "flows" and item.get("complete") is True
            for item in (generation.manifest or {}).get("adapters") or []
        )

        # --- knowledge store: entities and edges, three queries ---------------------
        entities = self.store.entities_by_type(self.tenant_id, (*NODE_KINDS, *_FOLDED, "scope"), with_properties=False)
        recommendations = self.store.entities_by_type(self.tenant_id, ("recommendation",))
        edges = self.store.edge_rows(self.tenant_id, _PREDICATES, known_at=known_at)
        by_id = {entity.entity_id: entity for entity in entities}
        nodes = {entity.entity_id: entity for entity in entities if entity.entity_type in NODE_KINDS}
        subscription_scopes = {
            entity.subscription_id.lower(): entity.display_name
            for entity in entities
            if entity.entity_type == "scope" and entity.normalized_id == f"/subscriptions/{entity.subscription_id.lower()}"
        }

        attached: dict[str, dict[str, int]] = defaultdict(lambda: {"disks": 0, "nics": 0})
        attached_ids: dict[str, list[str]] = defaultdict(list)
        host_pool: dict[str, str] = {}
        workload: dict[str, str] = {}
        talks: list[tuple[str, str, str, list[str]]] = []
        membership: list[tuple[str, str, str, str]] = []
        targets: dict[str, list[str]] = defaultdict(list)
        for assertion_id, subject, predicate, obj, value, evidence in edges:
            if predicate == "ATTACHED_TO":
                part = by_id.get(subject)
                if part is not None and part.entity_type in _FOLDED and obj in nodes:
                    attached[obj][_FOLDED[part.entity_type]] += 1
                    attached_ids[obj].append(part.normalized_id)
            elif predicate == "CLASSIFIED_AS":
                dimension, _, label = value.partition("=")
                if dimension == "workload" and label and subject in nodes:
                    workload[subject] = label
            elif predicate == "TARGETS":
                targets[obj].append(subject)
            elif predicate == "TALKS_TO":
                if subject in nodes and obj in nodes:
                    talks.append((assertion_id, subject, obj, evidence))
            elif subject in nodes and obj in nodes:
                if predicate == "MEMBER_OF" and nodes[obj].entity_type == "host_pool":
                    host_pool[subject] = obj
                membership.append((assertion_id, subject, obj, _EDGE_KINDS[predicate]))

        summaries = self.store.evidence_summaries(self.tenant_id, (refs[0] for *_, refs in talks if refs))
        flow_days = [_int(summary.get("days")) for summary in summaries.values()]
        build.flow_days = max((days for days in flow_days if days), default=_int(os.getenv("FLUX_KNOWLEDGE_FLOW_DAYS")) or 30)

        # --- analytical database -------------------------------------------------
        warnings = build.warnings
        inventory, subscription_names = self._inventory(nodes.values(), warnings)
        for sub, name in subscription_scopes.items():
            if name and name.lower() != sub:
                subscription_names.setdefault(sub, name)
        costs = self._costs({entity.subscription_id.lower() for entity in nodes.values() if entity.subscription_id}, warnings)
        audit = self._audit(warnings)
        recommendation_totals = self._recommendations(recommendations, targets, nodes)

        # --- nodes ------------------------------------------------------------------
        talked: set[str] = set()
        for _, subject, obj, _ in talks:
            talked.add(subject)
            talked.add(obj)
        not_in_inventory = 0
        for entity in nodes.values():
            normalized = entity.normalized_id
            external = entity.entity_type == "external"
            row = inventory.get(normalized)
            if entity.entity_type == "vm" and row is None:
                not_in_inventory += 1
            sub = entity.subscription_id.lower()
            sub_name = (row or {}).get("subscriptionName") or subscription_names.get(sub, "")
            flags: list[str] = []
            if entity.entity_type == "vm" and flows_complete and entity.entity_id not in talked:
                flags.append("noTraffic")
            finding = audit.get(normalized)
            if finding and finding.get("protectionStopped"):
                flags.append("protectionStopped")
            if row and row.get("powerOff"):
                flags.append("powerOff")
            work = workload.get(entity.entity_id, "")
            if not work and (entity.entity_id in host_pool or entity.entity_type == "host_pool"):
                work = "AVD"
            open_count, savings = recommendation_totals.get(entity.entity_id, (0, 0.0))
            node = {
                "id": entity.entity_id,
                "label": entity.display_name or normalized.rsplit("/", 1)[-1],
                "kind": entity.entity_type,
                "canonicalId": entity.canonical_id,
                "subscriptionId": sub,
                "subscriptionName": sub_name if not external else "",
                "resourceGroup": entity.resource_group,
                "region": entity.region or (row or {}).get("region", ""),
                "env": "" if external else env_from((row or {}).get("tags") or {}, sub_name),
                "workload": work,
                "hostPool": host_pool.get(entity.entity_id),
                "monthlyCost": None if external else self._monthly(costs, [normalized, *attached_ids.get(entity.entity_id, [])]),
                "attached": dict(attached[entity.entity_id]) if entity.entity_id in attached else {"disks": 0, "nics": 0},
                "recommendations": {"open": open_count, "monthlySavings": round(savings, 2)},
                "status": str((finding or {}).get("status") or ""),
                "flags": flags,
                "traffic": {"flows": 0, "peers": 0},
            }
            build.nodes.append(node)
            build.subscription[entity.entity_id] = None if external else sub
        build.nodes.sort(key=lambda node: (NODE_KINDS.index(node["kind"]), node["label"].lower(), node["id"]))
        if not_in_inventory:
            warnings.append(f"{not_in_inventory} VM(s) are not in the current inventory (seen only in flow logs or the AVD register); they have no status or tags.")
        if not flows_complete:
            warnings.append("The flow source was not complete in this generation; noTraffic is not flagged.")

        # --- edges ------------------------------------------------------------------
        for assertion_id, subject, obj, kind in membership:
            build.edges.append({"id": assertion_id, "source": subject, "target": obj, "kind": kind,
                                "flows": None, "bytes": None, "ports": [], "lastSeen": None})
        missing = 0
        for assertion_id, subject, obj, refs in talks:
            summary = summaries.get(refs[0]) if refs else None
            if summary is None:
                missing += 1
                summary = {}
            build.edges.append({
                "id": assertion_id, "source": subject, "target": obj, "kind": "talks_to",
                "flows": _int(summary.get("flows")) or 0, "bytes": _int(summary.get("bytes")),
                "ports": [str(port) for port in summary.get("ports") or []][:5],
                "lastSeen": str(summary.get("lastSeen") or "") or None,
            })
        if missing:
            warnings.append(f"{missing} traffic edge(s) have no flow evidence summary; their flows count as 0.")

        # --- AVD unattributed (bounded wait) ----------------------------------------
        if avd_job is not None:
            build.avd_job = avd_job
            remaining = max(0.0, self.avd_wait_seconds - (time.perf_counter() - started))
            if avd_job.done.wait(remaining):
                self._apply_avd(build, avd_job)
            else:
                build.avd_pending = True
        build.build_seconds = time.perf_counter() - started
        _logger.info(
            "estate map built in %.2fs: %d nodes, %d edges (generation %s, %s)",
            build.build_seconds, len(build.nodes), len(build.edges), build.generation_id, analytics_key,
        )
        return build

    def _inventory(self, entities: Iterable[Any], warnings: list[str]) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        """Tags, power state and region per node resource; subscription names."""
        wanted = {entity.normalized_id for entity in entities if entity.entity_type in _NODE_TYPES}
        rows: list[tuple[Any, ...]] = []
        names: list[tuple[Any, ...]] = []
        try:
            with self.database.connect(read_only=True) as db:
                rows = db.execute(
                    f"""
                    SELECT lower(resource_id), tags_json, json_extract_string(raw_json, '$.powerState'), subscription_name, region
                    FROM resources_current
                    WHERE lower(resource_type) IN ({', '.join('?' for _ in _NODE_TYPES)})
                    """,
                    list(_NODE_TYPES.values()),
                ).fetchall()
                names = db.execute(
                    "SELECT lower(subscription_id), max(subscription_name) FROM resources_current GROUP BY 1"
                ).fetchall()
        except Exception as error:  # noqa: BLE001 - the map still draws without inventory detail
            _logger.warning("estate map: inventory read failed: %s", error)
            warnings.append("Inventory detail (tags, power state) is unavailable; env comes from subscription names only.")
        inventory: dict[str, dict[str, Any]] = {}
        for resource_id, tags_json, power, subscription_name, region in rows:
            normalized = normalize_arm_id(resource_id)
            if normalized not in wanted:
                continue
            try:
                tags = json.loads(tags_json) if isinstance(tags_json, str) else (tags_json or {})
            except (TypeError, ValueError):
                tags = {}
            code = str(power or "").strip().lower()
            code = code[len("powerstate/"):] if code.startswith("powerstate/") else code
            inventory[normalized] = {
                "tags": tags if isinstance(tags, dict) else {},
                "powerOff": code in _POWER_OFF,
                "subscriptionName": str(subscription_name or ""),
                "region": str(region or "").lower(),
            }
        subscription_names = {str(sub): str(name) for sub, name in names if sub and name and str(name).lower() != str(sub)}
        return inventory, subscription_names

    def _costs(self, subscriptions: set[str], warnings: list[str]) -> dict[str, dict[str, float]]:
        """Amortized cost per resource and currency over the latest COST_DAYS billed days."""
        from .. import avd_cost

        end_day = None
        try:
            end_day = avd_cost.latest_billed_day(self.database, sorted(subscriptions))
        except Exception as error:  # noqa: BLE001
            _logger.warning("estate map: latest billed day unavailable: %s", error)
        if isinstance(end_day, datetime):
            end_day = end_day.date()
        if not isinstance(end_day, date):
            warnings.append("No amortized daily cost history is available; monthlyCost is null.")
            return {}
        start_day = end_day - timedelta(days=COST_DAYS - 1)
        try:
            with self.database.connect(read_only=True) as db:
                rows = db.execute(
                    """
                    SELECT lower(resource_id), currency, sum(amount) FROM daily_cost_history
                    WHERE cost_type = 'AmortizedCost' AND usage_date BETWEEN ? AND ?
                    GROUP BY 1, 2
                    """,
                    [start_day, end_day],
                ).fetchall()
        except Exception as error:  # noqa: BLE001
            _logger.warning("estate map: cost read failed: %s", error)
            warnings.append("Daily cost history could not be read; monthlyCost is null.")
            return {}
        costs: dict[str, dict[str, float]] = defaultdict(dict)
        currencies: set[str] = set()
        for resource_id, currency, amount in rows:
            key = normalize_arm_id(resource_id)
            costs[key][str(currency or "")] = costs[key].get(str(currency or ""), 0.0) + float(amount or 0.0)
            currencies.add(str(currency or ""))
        if len(currencies) > 1:
            warnings.append(f"Costs are in more than one currency ({', '.join(sorted(currencies))}); a node with mixed currencies has no monthlyCost.")
        return costs

    @staticmethod
    def _monthly(costs: dict[str, dict[str, float]], ids: list[str]) -> float | None:
        totals: dict[str, float] = defaultdict(float)
        for resource_id in ids:
            for currency, amount in (costs.get(resource_id) or {}).items():
                totals[currency] += amount
        if len(totals) != 1:
            return None
        amount = next(iter(totals.values()))
        return round(amount * (365.0 / 12.0) / COST_DAYS, 2)

    def _audit(self, warnings: list[str]) -> dict[str, dict[str, Any]]:
        from .. import storage_audit_store

        try:
            run = storage_audit_store.latest_run(self.database)
            findings = storage_audit_store.findings(self.database, str(run["runId"])) if run else []
        except Exception as error:  # noqa: BLE001
            _logger.warning("estate map: storage audit unavailable: %s", error)
            run, findings = None, []
        if run is None:
            warnings.append("No storage audit has run; storage status is blank.")
        result: dict[str, dict[str, Any]] = {}
        for item in findings:
            detail = item.get("detail") if isinstance(item.get("detail"), dict) else {}
            evidence = str(item.get("evidence") or "").lower()
            stopped = "protection stopped" in evidence or (_int(detail.get("stoppedItems")) or 0) > 0
            result[normalize_arm_id(item.get("resourceId"))] = {"status": item.get("status") or "", "protectionStopped": stopped}
        return result

    @staticmethod
    def _recommendations(recommendations: list[Any], targets: dict[str, list[str]], nodes: dict[str, Any]) -> dict[str, tuple[int, float]]:
        """(open count, counted monthly savings) per target node, from the opportunities the
        recommendations adapter materialized. Board rows are proposals, not opportunities."""
        by_id = {
            item.entity_id: item for item in recommendations
            if str(item.canonical_id).startswith("opportunity:")
        }
        totals: dict[str, tuple[int, float]] = {}
        for target, subjects in targets.items():
            if target not in nodes:
                continue
            count, savings = 0, 0.0
            for subject in subjects:
                item = by_id.get(subject)
                if item is None:
                    continue
                properties = item.properties or {}
                if str(properties.get("lifecycleStatus") or "open") != "open":
                    continue
                count += 1
                if properties.get("savingsCounted") is not False:
                    try:
                        savings += float(properties.get("estimatedMonthlySavings") or 0.0)
                    except (TypeError, ValueError):
                        pass
            if count:
                totals[target] = (count, savings)
        return totals

    # --- AVD unattributed ---------------------------------------------------------

    def _avd_start(self, analytics_key: str) -> _AvdJob | None:
        if self.unattributed is None:
            return None
        with self._lock:
            job = self._avd_jobs.get(analytics_key)
            if job is not None:
                return job
            job = _AvdJob()
            self._avd_jobs[analytics_key] = job
            while len(self._avd_jobs) > CACHE_SIZE:
                self._avd_jobs.popitem(last=False)
        provider = self.unattributed

        def run() -> None:
            try:
                ids, warnings = provider(self.database)
                job.ids, job.warnings = set(ids), list(warnings)
            except Exception as error:  # noqa: BLE001 - the flag is optional
                _logger.warning("estate map: AVD attribution failed: %s", error)
                job.warnings = [f"AVD attribution unavailable ({str(error)[:120]}); no unattributed flags."]
                with self._lock:
                    # Not kept: the next build tries again.
                    if self._avd_jobs.get(analytics_key) is job:
                        self._avd_jobs.pop(analytics_key, None)
            finally:
                job.done.set()

        threading.Thread(target=run, name="estate-map-avd", daemon=True).start()
        return job

    @staticmethod
    def _apply_avd(build: _Build, job: _AvdJob) -> None:
        by_canonical = {normalize_arm_id(node["canonicalId"]): node for node in build.nodes if node["kind"] != "external"}
        for resource_id in job.ids:
            node = by_canonical.get(resource_id)
            if node is not None and "unattributed" not in node["flags"]:
                node["flags"] = [*node["flags"], "unattributed"]
        build.warnings = [*build.warnings, *job.warnings]
        build.avd_pending = False

    # --- per-request scope --------------------------------------------------------

    def _scoped(self, build: _Build, scope: Scope) -> dict[str, Any]:
        allowed = scope.subscriptions

        def visible(node_id: str) -> bool:
            sub = build.subscription.get(node_id)
            if sub is None or allowed is None:
                return True  # external groups, or an unrestricted caller
            return bool(sub) and sub in allowed

        nodes = [node for node in build.nodes if visible(node["id"])]
        hidden = len(build.nodes) - len(nodes)
        ids = {node["id"] for node in nodes}
        edges = [edge for edge in build.edges if edge["source"] in ids and edge["target"] in ids]
        total_nodes, total_edges = len(nodes), len(edges)

        # Traffic over the visible edges, before any truncation: a node's real traffic.
        flows: dict[str, int] = defaultdict(int)
        peers: dict[str, set[str]] = defaultdict(set)
        degree: dict[str, int] = defaultdict(int)
        for edge in edges:
            degree[edge["source"]] += 1
            degree[edge["target"]] += 1
            if edge["kind"] == "talks_to":
                for one, other in ((edge["source"], edge["target"]), (edge["target"], edge["source"])):
                    flows[one] += edge["flows"] or 0
                    peers[one].add(other)

        nodes_truncated = len(nodes) > MAX_NODES
        dropped_edges = 0
        if nodes_truncated:
            ranked = sorted(
                nodes,
                key=lambda node: (node["kind"] == "vm", degree[node["id"]] == 0, -(node["monthlyCost"] or 0.0), -flows[node["id"]], node["id"]),
            )
            keep = {node["id"] for node in ranked[:MAX_NODES]}
            nodes = [node for node in nodes if node["id"] in keep]
            before = len(edges)
            edges = [edge for edge in edges if edge["source"] in keep and edge["target"] in keep]
            dropped_edges += before - len(edges)

        min_flows = 0
        edges_truncated = len(edges) > MAX_EDGES
        if edges_truncated:
            members = [edge for edge in edges if edge["kind"] in _MEMBERSHIP]
            talks = sorted((edge for edge in edges if edge["kind"] not in _MEMBERSHIP), key=lambda edge: (-(edge["flows"] or 0), edge["id"]))
            room = max(0, MAX_EDGES - len(members))
            kept = talks[:room]
            dropped_edges += len(talks) - len(kept)
            min_flows = (kept[-1]["flows"] or 0) if kept else ((talks[0]["flows"] or 0) + 1 if talks else 0)
            edges = members + kept

        out_nodes = [{**node, "flags": list(node["flags"]), "traffic": {"flows": flows[node["id"]], "peers": len(peers[node["id"]])}} for node in nodes]
        warnings = list(build.warnings)
        if build.avd_pending:
            warnings.append(AVD_PENDING_WARNING)
        return {
            "generationId": build.generation_id or None,
            "publicationId": build.publication_id or None,
            "builtAt": _iso(build.built_at),
            "window": {"flowDays": build.flow_days, "costDays": COST_DAYS},
            "nodes": out_nodes,
            "edges": [dict(edge) for edge in edges],
            "facets": _facets(out_nodes),
            "totals": {"nodes": total_nodes, "edges": total_edges, "hiddenByScope": hidden},
            "truncated": {"nodes": nodes_truncated, "edges": edges_truncated or dropped_edges > 0,
                          "droppedEdges": dropped_edges, "minFlowsApplied": min_flows},
            "limits": {"maxNodes": MAX_NODES, "maxEdges": MAX_EDGES},
            "warnings": warnings,
        }


def _facets(nodes: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    def count(field: str, name_field: str | None = None) -> list[dict[str, Any]]:
        counts: dict[str, int] = defaultdict(int)
        names: dict[str, str] = {}
        for node in nodes:
            # The id is the node's own value, so a facet filters by equality.
            key = str(node.get(field) or "")
            if not key:
                continue
            counts[key] += 1
            names.setdefault(key, str(node.get(name_field) or "") if name_field else key)
        return sorted(
            ({"id": key, "name": names[key] or key, "count": total} for key, total in counts.items()),
            key=lambda item: (-item["count"], item["name"].lower()),
        )

    return {
        "subscriptions": count("subscriptionId", "subscriptionName"),
        "resourceGroups": count("resourceGroup"),
        "regions": count("region"),
        "envs": count("env"),
        "kinds": count("kind"),
        "workloads": count("workload"),
    }
