import threading
import time
import unittest
from unittest.mock import patch

import api.jobs as jobs
from api import job_heartbeat
from api.job_heartbeat import watchdog_heartbeat


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class WatchdogHeartbeatTests(unittest.TestCase):
    def test_beats_while_the_block_runs_and_names_the_blocking_frame(self):
        lines: list[str] = []
        with watchdog_heartbeat("flux-avd", interval=0.02, max_seconds=0, emit=lines.append):
            self.assertTrue(_wait_for(lambda: len(lines) >= 2))
        self.assertTrue(lines[0].startswith("flux-avd: still running after "))
        self.assertIn("test_job_heartbeat.py", lines[0])
        self.assertIn("_wait_for", lines[0])

    def test_stops_beating_when_the_block_ends(self):
        lines: list[str] = []
        with watchdog_heartbeat("job", interval=0.02, max_seconds=0, emit=lines.append):
            _wait_for(lambda: lines)
        count = len(lines)
        time.sleep(0.1)
        self.assertEqual(len(lines), count)
        self.assertFalse(any(thread.name == "flux-job-heartbeat" for thread in threading.enumerate()))

    def test_gives_up_after_the_cap_so_the_watchdog_can_end_a_stuck_run(self):
        lines: list[str] = []
        with watchdog_heartbeat("job", interval=0.02, max_seconds=0.05, emit=lines.append):
            self.assertTrue(_wait_for(lambda: any("heartbeats stop here" in line for line in lines)))
            count = len(lines)
            time.sleep(0.1)
        self.assertEqual(len(lines), count)
        self.assertIn("heartbeats stop here", lines[-1])

    def test_nested_blocks_share_the_outermost_heartbeat(self):
        outer: list[str] = []
        inner: list[str] = []
        with watchdog_heartbeat("outer", interval=0.02, max_seconds=0, emit=outer.append):
            with watchdog_heartbeat("inner", interval=0.02, max_seconds=0, emit=inner.append):
                _wait_for(lambda: len(outer) >= 2)
            self.assertEqual(
                sum(1 for thread in threading.enumerate() if thread.name == "flux-job-heartbeat"), 1,
            )
        self.assertEqual(inner, [])
        self.assertTrue(outer)

    def test_a_failing_emitter_never_breaks_the_job(self):
        calls = []

        def broken(line: str) -> None:
            calls.append(line)
            raise OSError("stdout closed")

        with watchdog_heartbeat("job", interval=0.02, max_seconds=0, emit=broken):
            self.assertTrue(_wait_for(lambda: len(calls) >= 2))

    def test_an_exception_in_the_block_still_stops_the_heartbeat(self):
        with self.assertRaises(RuntimeError):
            with watchdog_heartbeat("job", interval=0.02, max_seconds=0, emit=lambda line: None):
                raise RuntimeError("boom")
        self.assertEqual(job_heartbeat._depth, 0)
        self.assertFalse(any(thread.name == "flux-job-heartbeat" for thread in threading.enumerate()))


class DeploymentGuardedHeartbeatTests(unittest.TestCase):
    def test_guarded_jobs_run_inside_the_heartbeat_labelled_with_the_webjob(self):
        seen = []

        @jobs.deployment_guarded
        def job() -> int:
            seen.append(job_heartbeat._depth)
            return 7

        with patch.dict("os.environ", {"WEBJOBS_NAME": "flux-avd"}), \
                patch.object(jobs, "watchdog_heartbeat", wraps=watchdog_heartbeat) as heartbeat, \
                patch.object(jobs, "deployment_lease") as lease:
            lease.return_value.__enter__.return_value = None
            lease.return_value.__exit__.return_value = False
            self.assertEqual(job(), 7)
        heartbeat.assert_called_once_with("flux-avd")
        self.assertEqual(seen, [1])
        self.assertEqual(job_heartbeat._depth, 0)


if __name__ == "__main__":
    unittest.main()
