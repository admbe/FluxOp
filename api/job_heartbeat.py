"""Keep the Kudu WebJob watchdog fed while a scheduled job blocks.

Kudu aborts a triggered WebJob after 120 seconds with neither output nor CPU
("Command 'python run.py' was aborted due to no output nor CPU activity").
Jobs block silently far longer than that: waiting out the writer lease
(FLUX_WRITER_LEASE_WAIT_SECONDS, 300 s) or one slow Resource Graph / ARM
call. On 2026-10-16 flux-avd had lost 21 of its last 40 runs that way, and
flux-daily lost the 2026-10-11 inventory and policy sync because the abort
came before it queued them.

``deployment_guarded`` (api/jobs.py) wraps every scheduled job in
``watchdog_heartbeat``. Each beat says where the main thread is, so a run
that really is stuck can be diagnosed from its log; after
FLUX_JOB_HEARTBEAT_MAX_SECONDS the beats stop and the watchdog is free to end
it, so a hung job still cannot hold its singleton lock for ever.
"""

from __future__ import annotations

from contextlib import contextmanager
import os
import sys
import threading
import time
import traceback
from typing import Callable, Iterator

INTERVAL_SECONDS = 60.0

_lock = threading.Lock()
_depth = 0
_stop: threading.Event | None = None
_thread: threading.Thread | None = None


def _print(line: str) -> None:
    print(line, flush=True)


def where(thread_id: int) -> str:
    """The innermost Flux frame of a thread, and the frame it is blocked in."""
    frame = sys._current_frames().get(thread_id)
    if frame is None:
        return "an unknown frame"
    stack = traceback.extract_stack(frame)
    if not stack:
        return "an unknown frame"

    def label(entry: traceback.FrameSummary) -> str:
        path = entry.filename.replace("\\", "/")
        if "/api/" in path:
            path = "api/" + path.rsplit("/api/", 1)[1]
        else:
            path = path.rsplit("/", 1)[-1]
        return f"{path}:{entry.lineno} {entry.name}"

    innermost = stack[-1]
    own = next(
        (
            entry for entry in reversed(stack)
            if "/api/" in entry.filename.replace("\\", "/") and not entry.filename.endswith("job_heartbeat.py")
        ),
        None,
    )
    if own is None or own is innermost:
        return label(innermost)
    return f"{label(own)} (blocked in {label(innermost)})"


def _beat(
    label: str,
    thread_id: int,
    stop: threading.Event,
    interval: float,
    max_seconds: float,
    emit: Callable[[str], None],
) -> None:
    started = time.monotonic()
    while not stop.wait(interval):
        elapsed = time.monotonic() - started
        try:
            if max_seconds > 0 and elapsed > max_seconds:
                emit(
                    f"{label}: still running after {int(elapsed)}s; heartbeats stop here "
                    f"(FLUX_JOB_HEARTBEAT_MAX_SECONDS={int(max_seconds)}), so the WebJob watchdog "
                    f"can end the run if it is stuck in {where(thread_id)}."
                )
                return
            emit(f"{label}: still running after {int(elapsed)}s, in {where(thread_id)}.")
        except Exception:  # noqa: BLE001 - a heartbeat must never kill the job
            pass


def _default_max_seconds() -> float:
    try:
        return float(os.environ.get("FLUX_JOB_HEARTBEAT_MAX_SECONDS", "10800"))
    except ValueError:
        return 10800.0


@contextmanager
def watchdog_heartbeat(
    label: str,
    *,
    interval: float = INTERVAL_SECONDS,
    max_seconds: float | None = None,
    emit: Callable[[str], None] = _print,
) -> Iterator[None]:
    """Print a progress line every ``interval`` seconds until the block ends.

    Reentrant: a job that calls other guarded jobs (flux-daily runs three)
    keeps the one heartbeat started by the outermost call.
    """
    global _depth, _stop, _thread
    with _lock:
        _depth += 1
        if _depth == 1:
            _stop = threading.Event()
            _thread = threading.Thread(
                target=_beat,
                args=(
                    label,
                    threading.get_ident(),
                    _stop,
                    interval,
                    _default_max_seconds() if max_seconds is None else max_seconds,
                    emit,
                ),
                name="flux-job-heartbeat",
                daemon=True,
            )
            _thread.start()
    try:
        yield
    finally:
        with _lock:
            _depth -= 1
            stop, thread = (_stop, _thread) if _depth == 0 else (None, None)
            if _depth == 0:
                _stop = _thread = None
        if stop is not None and thread is not None:
            stop.set()
            thread.join(timeout=5)
