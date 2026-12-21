from pathlib import Path
import sys


application_root = Path("/home/site/wwwroot")
if not (application_root / "api").exists():
    application_root = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(application_root))

from api.storage_audit_job import storage_audit_sync


# Weekly, Monday 05:00 UTC: dormancy is a slow signal and the audit reads
# metrics for every storage account in the estate. Read-only - it classifies
# and records, and never deletes (docs/DORMANT-STORAGE.md).
raise SystemExit(storage_audit_sync())
