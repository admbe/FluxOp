from pathlib import Path
import sys


application_root = Path("/home/site/wwwroot")
if not (application_root / "api").exists():
    application_root = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(application_root))

from api.avd_job import avd_sync


# Resource Graph + Log Analytics into DuckDB under the writer lease. No
# snapshot publication here: the sync worker and flux-disk-tiering publish at
# least every 6 hours, and a full copy every 2 hours for this source alone
# would dominate the publication load (see api/avd_job.py).
raise SystemExit(avd_sync())
