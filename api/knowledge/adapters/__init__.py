"""Relationship adapters: reproducible projections of identified source versions.

Each adapter reads one source through the existing domain code, never a copy
of its logic, and returns an AdapterResult. The store decides what is new,
changed or gone; the adapter only reports what the source says right now and
whether it saw the whole scope.
"""
from __future__ import annotations

from .common import ExtractContext
from .sql import extract as extract_sql
from .avd import extract as extract_avd
from .recommendations import extract as extract_recommendations
from .flows import extract as extract_flows

__all__ = ["ExtractContext", "extract_sql", "extract_avd", "extract_recommendations", "extract_flows"]
