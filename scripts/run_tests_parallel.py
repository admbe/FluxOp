"""Run the unittest suite in parallel, one process per test module.

The CI gate ran every test module in one process (~27 minutes on ci-dev).
This runner discovers tests/test_*.py and runs each module as its own
`python -m unittest -v <module>` process from a shared queue, largest file
first, so whichever worker is free takes the next module and the slowest
modules start early. The PostgreSQL-backed modules share one throwaway
database (FLUX_TEST_POSTGRES_URL), so they run one at a time in their own
lane. Every test module already isolates its files in temporary
directories.

It fails when any module fails, and when the number of tests that ran
differs from what discovery found, so a module that crashes or is skipped
by the runner cannot pass silently. Each failing module's output is
printed in full.

    python scripts/run_tests_parallel.py            # workers = min(8, CPUs)
    python scripts/run_tests_parallel.py --workers 4
    FLUX_TEST_WORKERS=1 python scripts/run_tests_parallel.py   # serial
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
POSTGRES_MARKER = "FLUX_TEST_POSTGRES_URL"
RAN = re.compile(r"^Ran (\d+) tests? in", re.M)
SUMMARY = re.compile(r"^(OK|FAILED)(?: \((.*)\))?$", re.M)


def discover() -> list[Path]:
    return sorted(TESTS.glob("test_*.py"))


def module_name(path: Path) -> str:
    return f"tests.{path.stem}"


def count_tests() -> int:
    """What `python -m unittest discover -s tests` would run, counted by
    unittest's own discovery rather than by this script's glob."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    suite = unittest.TestLoader().discover(str(TESTS))
    return suite.countTestCases()


def run_module(name: str) -> tuple[str, int, str, float]:
    started = time.monotonic()
    completed = subprocess.run(
        [sys.executable, "-m", "unittest", "-v", name],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    return name, completed.returncode, completed.stdout + completed.stderr, time.monotonic() - started


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    default_workers = int(os.environ.get("FLUX_TEST_WORKERS", "0")) or min(8, os.cpu_count() or 1)
    parser.add_argument("--workers", type=int, default=default_workers)
    args = parser.parse_args()
    workers = max(1, args.workers)

    paths = discover()
    modules = [module_name(path) for path in paths]
    expected = count_tests()
    postgres = [module_name(p) for p in paths if POSTGRES_MARKER in p.read_text(encoding="utf-8")]
    general = [module_name(p) for p in sorted(paths, key=lambda item: item.stat().st_size, reverse=True)
               if module_name(p) not in postgres]
    print(f"{len(modules)} modules ({len(postgres)} PostgreSQL-backed), {expected} tests, {workers} workers", flush=True)

    work: queue.Queue[str] = queue.Queue()
    for name in general:
        work.put(name)
    results: list[tuple[str, int, str, float]] = []
    lock = threading.Lock()

    def record(result: tuple[str, int, str, float]) -> None:
        name, code, output, seconds = result
        summary = SUMMARY.findall(output)
        status = summary[-1][0] if summary else "NO SUMMARY"
        with lock:
            results.append(result)
            print(f"[{len(results):3}/{len(modules)}] {name}: {status} in {seconds:.0f}s", flush=True)

    def general_worker() -> None:
        while True:
            try:
                name = work.get_nowait()
            except queue.Empty:
                return
            record(run_module(name))

    def postgres_lane() -> None:
        for name in postgres:
            record(run_module(name))
        general_worker()  # then help with whatever is left

    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(postgres_lane)] + [pool.submit(general_worker) for _ in range(workers - 1)]
        for future in futures:
            future.result()
    elapsed = time.monotonic() - started

    ran_total = 0
    failed: list[str] = []
    for name, code, output, _seconds in sorted(results):
        ran_total += sum(int(match) for match in RAN.findall(output))
        summary = SUMMARY.findall(output)
        if code != 0 or not summary or summary[-1][0] != "OK":
            failed.append(name)
            print(f"----- {name} (exit {code}) -----\n{output}\n----- end {name} -----", flush=True)

    slowest = sorted(results, key=lambda item: item[3], reverse=True)[:5]
    print("slowest: " + ", ".join(f"{name} {seconds:.0f}s" for name, _c, _o, seconds in slowest), flush=True)
    print(f"Ran {ran_total} tests in {elapsed:.1f}s across {workers} workers", flush=True)
    if len(results) != len(modules):
        print(f"FAILED: {len(modules)} modules discovered, {len(results)} run", flush=True)
        return 1
    if ran_total != expected:
        print(f"FAILED: discovery found {expected} tests but {ran_total} ran", flush=True)
        return 1
    if failed:
        print(f"FAILED: {', '.join(failed)}", flush=True)
        return 1
    print("OK", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
