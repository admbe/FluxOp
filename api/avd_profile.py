"""FSLogix profile storage for the Virtual Desktop estate (docs/AVD-MONITORING.md, "Estate cost").

Profile storage is a third of the AVD bill and none of it sits on a session
host, so the per-pool view cannot see it. Premium file shares bill on
**provisioned** capacity, not what they hold (2026-09-20: 10,240 GiB
provisioned for 4,353 GiB used on the UK South share), so the estate view
needs each share's quota and usage, not just the account's cost.

Collection (``collect_profile_shares``): every storage account with a file
endpoint in the configured subscriptions, from Resource Graph, then one ARM
``shares?$expand=stats`` read per account, which returns quota and usage in a
single call. Bounded by ``MAX_ACCOUNTS``; an account that refuses the read
(no file service, no access) is recorded and skipped, never fatal.

Attribution (``attribute_account``, pure): which host pools an account serves,
in this order, the first that matches wins:

1. a hand-set virtual tag ``avd-pool`` naming one or more pools;
2. the account sits in a resource group that holds a pool's session hosts;
3. a share name or the account name carries a pool's distinguishing token
   (``fslogix-infosys`` -> ``prod-infosys-eastus``; ``prodmesavdwus3`` ->
   ``prod-mes-westus3``), preferring pools in the account's region.

Anything else is counted in the estate and left out of every pool, and the
page says so: an unattributed account is a tag waiting to be set, not a cost
to hide.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

TAG_KEY = "avd-pool"
SHARES_API_VERSION = "2023-05-01"
MAX_ACCOUNTS = 400
GIB = 1024 ** 3

# A share is profile storage when its name says so.
PROFILE_PATTERNS = ("fslogix", "profile", "remoteapp", "avd", "vdi", "wvd", "msix", "appattach")
# Tokens that say nothing about which pool a resource serves.
GENERIC_TOKENS = frozenset(
    {
        "prod", "dev", "test", "uat", "avd", "vdi", "wvd", "pool", "vdpool", "hp", "hostpool", "fd", "ra",
        "fslogix", "profile", "profiles", "remoteapp", "remoteapps", "share", "storage", "sa", "st",
        "uk", "us", "eu", "uks", "wus3", "wus", "eus", "westus3", "westus", "eastus", "eastus2", "uksouth",
        "ukwest", "northeurope", "westeurope", "centralus", "rg", "sub", "01", "02", "1", "2", "3",
    }
)
# Single-line: Resource Graph truncates multi-line strings through some clients.
# ``kind`` is a KQL keyword: aliasing a projected column to it made Resource
# Graph reject the whole query (HTTP 400 InvalidQuery), so the profile-share
# collector had never succeeded. Alias like the inventory query does
# (resourceKind, skuName) and never shadow ``sku`` either.
ACCOUNTS_QUERY = (
    "Resources | where type =~ 'microsoft.storage/storageaccounts' "
    "| where isnotempty(properties.primaryEndpoints.file) "
    "| project id = tolower(id), name, subscriptionId = tolower(subscriptionId), "
    "resourceGroup = tolower(resourceGroup), location = tolower(location), skuName = tostring(sku.name), "
    "resourceKind = tostring(kind), tags"
)

_TOKEN = re.compile(r"[^a-z0-9]+")


@dataclass
class ProfileCollection:
    """Every file share found, with what could not be read.

    ``errors`` are account-level: an account whose shares were not listed (or
    were listed only in part), or accounts past the bound. They make the run
    partial, because shares may be missing. ``share_errors`` are single-share
    usage reads: the share is still listed, only its used GiB is unknown."""

    shares: list[dict[str, Any]] = field(default_factory=list)
    accounts: int = 0
    read: int = 0
    errors: list[str] = field(default_factory=list)
    share_errors: list[str] = field(default_factory=list)
    calls: int = 0
    truncated: bool = False

    def record_error(self, context: str, error: Exception) -> None:
        self.errors.append(f"{context}: {type(error).__name__}: {str(error)[:200]}")


def _number(value: Any) -> float | None:
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def is_profile_share(name: str) -> bool:
    lowered = str(name or "").lower()
    return any(pattern in lowered for pattern in PROFILE_PATTERNS)


def tokens(value: str) -> set[str]:
    """Distinguishing tokens of a name: lower-case, split on anything that is
    not a letter or digit, generic words dropped."""
    return {token for token in _TOKEN.split(str(value or "").lower()) if token and token not in GENERIC_TOKENS}


def collect_profile_shares(arg: Any, arm: Any, subscription_ids: Iterable[str], *, max_accounts: int = MAX_ACCOUNTS) -> ProfileCollection:
    """Read every file share (quota and usage) in the subscriptions' storage accounts."""
    result = ProfileCollection()
    ids = sorted({str(item).strip().lower() for item in subscription_ids if str(item or "").strip()})
    if not ids:
        return result
    accounts = arg.query(ids, ACCOUNTS_QUERY)
    result.calls += 1
    result.accounts = len(accounts)
    if len(accounts) > max_accounts:
        result.truncated = True
        result.errors.append(f"{len(accounts)} storage accounts have file endpoints; only the first {max_accounts} were read.")
    # A failed listing is read once more after every other account. In
    # production one random account a run failed with "[Errno 99] Cannot
    # assign requested address" (outbound ports exhausted for a few seconds,
    # longer than the transport's own retries); that single failure made every
    # run partial and failed flux-knowledge-materialize 27 times in 40.
    retry: list[Mapping[str, Any]] = []
    for account in accounts[:max_accounts]:
        if not _read_account(result, arm, account, final=False):
            retry.append(account)
    for account in retry:
        _read_account(result, arm, account, final=True)
    return result


def _read_account(result: ProfileCollection, arm: Any, account: Mapping[str, Any], *, final: bool) -> bool:
    """Append one account's shares; False when its listing failed and was not recorded."""
    account_id = str(account.get("id") or "").lower()
    if not account_id:
        return True
    try:
        # ``$expand=stats`` is valid only on a single share GET; on the
        # list endpoint ARM answers 400 InvalidQueryParameterValue for
        # every account. List first, then fetch usage per share.
        items, cut = arm.get_list(
            f"{account_id}/fileServices/default/shares",
            api_version=SHARES_API_VERSION,
        )
    except Exception as error:  # noqa: BLE001 - one account must not stop the rest
        if not final:
            return False
        result.record_error(account.get("name") or account_id, error)
        return True
    finally:
        result.calls += 1
    result.read += 1
    if cut:
        # The page cap stopped the listing: shares beyond it are missing.
        result.truncated = True
        result.errors.append(f"{account.get('name') or account_id}: share list cut short at {len(items)} share(s) by the page limit")
    tags = account.get("tags") if isinstance(account.get("tags"), Mapping) else {}
    for item in items:
        properties = item.get("properties") if isinstance(item.get("properties"), Mapping) else {}
        share_name = str(item.get("name") or "")
        if share_name and properties.get("shareUsageBytes") is None:
            # Usage lives behind the per-share GET; a failure leaves
            # usedGib unknown for that share and is recorded, never fatal.
            try:
                stats, _ = arm.get_list(
                    f"{account_id}/fileServices/default/shares/{share_name}",
                    api_version=SHARES_API_VERSION,
                    params={"$expand": "stats"},
                )
                stat_properties = stats[0].get("properties") if stats and isinstance(stats[0].get("properties"), Mapping) else {}
                if stat_properties:
                    properties = {**properties, **stat_properties}
            except Exception as error:  # noqa: BLE001 - one share's stats must not stop the rest
                result.share_errors.append(
                    f"{account.get('name') or account_id}/{share_name} stats: {type(error).__name__}: {str(error)[:200]}"
                )
            finally:
                result.calls += 1
        quota = _number(properties.get("shareQuota"))
        provisioned = quota if quota else _number(
            properties.get("provisionedStorageGib") or properties.get("provisionedStorageGiB")
        )
        used_bytes = _number(properties.get("shareUsageBytes"))
        result.shares.append(
            {
                "accountId": account_id,
                "accountName": str(account.get("name") or account_id.rsplit("/", 1)[-1]),
                "subscriptionId": str(account.get("subscriptionId") or "").lower(),
                "resourceGroup": str(account.get("resourceGroup") or "").lower(),
                "location": str(account.get("location") or "").lower(),
                "sku": str(account.get("skuName") or account.get("sku") or ""),
                "kind": str(account.get("resourceKind") or account.get("kind") or ""),
                "shareName": str(item.get("name") or ""),
                "provisionedGib": provisioned,
                "usedGib": round(used_bytes / GIB, 2) if used_bytes is not None else None,
                "accessTier": str(properties.get("accessTier") or ""),
                "tags": {str(key): str(value) for key, value in tags.items()},
            }
        )
    return True


# ---------------------------------------------------------------- attribution (pure)


def _pool_candidates(names: Iterable[str], pools: list[dict[str, Any]], *, substring: bool) -> set[str]:
    """Pool ids whose distinguishing tokens appear in the names."""
    found: set[str] = set()
    for name in names:
        name_tokens = tokens(name)
        squashed = _TOKEN.sub("", str(name or "").lower())
        for pool in pools:
            pool_tokens = tokens(pool.get("name", ""))
            for token in pool_tokens:
                if token in name_tokens:
                    found.add(pool["id"])
                elif len(token) >= 3 and any(other.startswith(token) or token.startswith(other) for other in name_tokens if len(other) >= 3):
                    found.add(pool["id"])
                elif substring and len(token) >= 4 and token in squashed:
                    found.add(pool["id"])
    return found


def attribute_account(
    account: Mapping[str, Any],
    pools: list[dict[str, Any]],
    *,
    tag_value: str = "",
) -> tuple[list[str], str]:
    """(pool ids, method) for one storage account.

    ``pools``: ``{"id", "name", "location", "resourceGroups": {(subscription, group), ...}}``.
    ``tag_value``: the effective ``avd-pool`` virtual tag, pool names or ids separated by ``;`` or ``,``.
    """
    by_id = {pool["id"]: pool for pool in pools}
    by_name = {str(pool.get("name", "")).lower(): pool["id"] for pool in pools}
    if tag_value:
        wanted = [part.strip().lower() for part in re.split(r"[;,]", tag_value) if part.strip()]
        tagged = [by_name[item] if item in by_name else item for item in wanted if item in by_name or item in by_id]
        if tagged:
            return sorted(set(tagged)), "tag"
    location = (account.get("subscriptionId", ""), account.get("resourceGroup", ""))
    in_group = sorted(pool["id"] for pool in pools if location in (pool.get("resourceGroups") or set()))
    if in_group:
        return in_group, "resource-group"
    shares = [str(name) for name in account.get("shareNames") or []]
    candidates = _pool_candidates(shares, pools, substring=False) | _pool_candidates([account.get("name", "")], pools, substring=True)
    if candidates:
        region = str(account.get("location") or "").lower()
        same_region = {pool for pool in candidates if region and str(by_id[pool].get("location") or "").lower() == region}
        chosen = same_region or candidates
        return sorted(chosen), "name"
    return [], "unattributed"


def account_rows(shares: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Shares folded to one row per account: provisioned and used summed,
    share names listed, profile flag set when any share looks like one."""
    accounts: dict[str, dict[str, Any]] = {}
    for share in shares:
        account_id = str(share.get("accountId") or "").lower()
        if not account_id:
            continue
        entry = accounts.setdefault(
            account_id,
            {
                "id": account_id,
                "name": share.get("accountName") or account_id.rsplit("/", 1)[-1],
                "subscriptionId": share.get("subscriptionId") or "",
                "resourceGroup": share.get("resourceGroup") or "",
                "location": share.get("location") or "",
                "sku": share.get("sku") or "",
                "kind": share.get("kind") or "",
                "shareNames": [],
                "provisionedGib": 0.0,
                "usedGib": 0.0,
                "measured": False,
                "profile": False,
                "tags": dict(share.get("tags") or {}),
            },
        )
        entry["shareNames"].append(share.get("shareName") or "")
        if share.get("provisionedGib") is not None:
            entry["provisionedGib"] += float(share["provisionedGib"])
        if share.get("usedGib") is not None:
            entry["usedGib"] += float(share["usedGib"])
            entry["measured"] = True
        if is_profile_share(share.get("shareName") or ""):
            entry["profile"] = True
    for entry in accounts.values():
        entry["shareNames"].sort()
        if not entry["profile"]:
            # The account name can say it too (hekfslogix, prodavdinfsysuks).
            entry["profile"] = is_profile_share(entry["name"])
    return sorted(accounts.values(), key=lambda item: item["name"].lower())


def is_premium(sku: str) -> bool:
    return str(sku or "").lower().startswith("premium")


# Right-sizing: premium shares bill on provisioned capacity. Target is used
# plus 30% headroom, never below 100 GiB. The rate is the account's own
# cost per provisioned GiB, capped at the premium list rate so an account
# whose bill is mostly transactions is not credited with a capacity saving
# it cannot make.
RIGHTSIZE_HEADROOM = 1.3
RIGHTSIZE_FLOOR_GIB = 100.0
PREMIUM_RATE_CAP_PER_GIB_MONTH = 0.20


def rightsize_saving(provisioned_gib: float, used_gib: float | None, cost: float | None, days: int, *, sku: str) -> float | None:
    """What right-sizing one account would take off the window's cost, or None
    when it cannot be worked out (no usage measured, no cost, not premium)."""
    if not is_premium(sku) or used_gib is None or cost is None or not provisioned_gib or provisioned_gib <= 0 or days <= 0:
        return None
    target = max(RIGHTSIZE_FLOOR_GIB, used_gib * RIGHTSIZE_HEADROOM)
    if provisioned_gib <= target:
        return 0.0
    rate = min(cost / provisioned_gib, PREMIUM_RATE_CAP_PER_GIB_MONTH * days / 30.4375)
    return round((provisioned_gib - target) * rate, 2)
