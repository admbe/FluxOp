from pathlib import Path
import sys


application_root = Path("/home/site/wwwroot")
if not (application_root / "api").exists():
    application_root = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(application_root))

from api.jobs import _with_publication, analytics_history_prune, scheduled_sync
from api.sql_posture_job import sql_posture_sync


# Prune before queueing: scheduled_sync only queues, and the embedded worker
# starts on it within seconds. Pruning second meant this job took the writer
# lease from under the sync it had just requested (inventory, 2026-10-04).
prune_result = analytics_history_prune()
sync_result = scheduled_sync(["inventory", "policy"])
# SQL posture (docs/SQL-WORKLOADS.md): server exposure, identity and the
# activity log, read with the managed identity. It writes DuckDB, so the
# wrapper publishes a snapshot afterwards as every data-writing job does.
posture_result = _with_publication(sql_posture_sync())
raise SystemExit(sync_result or prune_result or posture_result)
