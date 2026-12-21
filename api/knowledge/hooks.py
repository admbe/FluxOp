"""Change notifications from other Flux stores into the knowledge outbox.

The operational store and the knowledge store are different databases, so
there is no shared transaction. A tag write commits first; then the
listener records an outbox event. If the listener fails, the tag write
stands and the next materialization still sees the tag through the
classifier. The outbox is a durable trace, never a dependency.
"""
from __future__ import annotations

import logging
from typing import Any, Callable

_logger = logging.getLogger(__name__)

Listener = Callable[[str, list[dict[str, Any]]], None]

_listeners: list[Listener] = []


def register(listener: Listener) -> None:
    if listener not in _listeners:
        _listeners.append(listener)


def unregister(listener: Listener) -> None:
    if listener in _listeners:
        _listeners.remove(listener)


def notify(kind: str, items: list[dict[str, Any]]) -> None:
    """Best effort; a listener's failure is logged, never raised into the writer."""
    for listener in list(_listeners):
        try:
            listener(kind, items)
        except Exception as error:  # noqa: BLE001 - see module docstring
            _logger.warning("knowledge hook %s failed: %s", kind, str(error)[:200])
