from pathlib import Path
import sys


application_root = Path("/home/site/wwwroot")
if not (application_root / "api").exists():
    application_root = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(application_root))

from api.jobs import vm_power_sampler_sync


# One Resource Graph query every 15 minutes, written to PostgreSQL only: no
# DuckDB writer lease and no snapshot publication (see the job docstring).
raise SystemExit(vm_power_sampler_sync())
