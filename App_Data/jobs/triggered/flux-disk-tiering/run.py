from pathlib import Path
import sys


application_root = Path("/home/site/wwwroot")
if not (application_root / "api").exists():
    application_root = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(application_root))

from api.disk_tiering_job import disk_tiering_sync
from api.jobs import _with_publication


raise SystemExit(_with_publication(disk_tiering_sync()))
