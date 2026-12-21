"""Retention for ``retail_price_snapshots``.

The retail prices job (``api.jobs.retail_prices_sync``, four runs a day)
appends one row per governed price key and run; until 2026-09-13 nothing
ever deleted, so the table grew without bound on the 23.6 GB production
database.

What must survive, because of how the table is read:

* ``retail_prices_current`` (optimizer, right-sizing, valuation) takes the
  newest ``status = 'matched'`` row per key, so a key's newest matched row
  is kept however old it is -- a key whose recent attempts all errored
  still prices from its last good rate.
* ``retail_price_attempts_current`` (``retail_price_requests``, which
  decides what to refresh) takes the newest row of any status per key, so
  a key's newest row is kept.
* Everything younger than the retention window is kept, so a run's rows
  can be compared with the previous runs' for the window.

The key is ``(arm_region_name, arm_sku_name, price_profile, currency)``,
the partition of both views and the columns of the ART index
``idx_retail_price_key``. The table is never altered (ART); a DELETE is
fine. The sweep runs inside the writer lease after a successful import.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any

_logger = logging.getLogger("flux.retail_price_retention")

DEFAULT_RETENTION_DAYS = 90

# Rows older than the cutoff go unless they are the key's newest attempt
# or its newest matched price. Ties on observed_at (one run writes every
# key with the same timestamp) keep every tied row, which is harmless.
_PRUNE_SQL = """
DELETE FROM retail_price_snapshots
WHERE observed_at < ?
  AND NOT EXISTS (
    SELECT 1
    FROM (
        SELECT arm_region_name, arm_sku_name, price_profile, currency,
               max(observed_at) AS latest_any,
               max(observed_at) FILTER (WHERE status = 'matched') AS latest_matched
        FROM retail_price_snapshots
        GROUP BY arm_region_name, arm_sku_name, price_profile, currency
    ) AS keep
    WHERE keep.arm_region_name = retail_price_snapshots.arm_region_name
      AND keep.arm_sku_name = retail_price_snapshots.arm_sku_name
      AND keep.price_profile = retail_price_snapshots.price_profile
      AND keep.currency = retail_price_snapshots.currency
      AND (
          retail_price_snapshots.observed_at = keep.latest_any
          OR retail_price_snapshots.observed_at = keep.latest_matched
      )
  )
"""


def prune_retail_price_snapshots(
    database: Any,
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Delete expired retail price rows; returns counts for the job log.

    ``retention_days`` <= 0 disables the sweep. The delete runs under
    ``database.writer_lease()`` in one connection, as every mutable write
    must.
    """
    from .database import utc_now

    if retention_days <= 0:
        return {"deleted": 0, "remaining": None, "cutoff": None, "disabled": True}
    cutoff = (now or utc_now()) - timedelta(days=int(retention_days))
    with database.writer_lease(), database.connect() as db:
        deleted = int(db.execute(_PRUNE_SQL, [cutoff]).fetchone()[0])
        remaining = int(
            db.execute("SELECT count(*) FROM retail_price_snapshots").fetchone()[0]
        )
    _logger.info(
        "retail_price_snapshots retention: deleted %s rows older than %s, %s remain.",
        deleted,
        cutoff.isoformat(),
        remaining,
    )
    return {
        "deleted": deleted,
        "remaining": remaining,
        "cutoff": cutoff.isoformat(),
        "disabled": False,
    }
