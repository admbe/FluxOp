from __future__ import annotations

import sys
from pathlib import Path


root = Path(__file__).resolve().parents[4]
if str(root) not in sys.path:
    sys.path.insert(0, str(root))

from api.jobs import knowledge_materialize_sync


raise SystemExit(knowledge_materialize_sync())
