from __future__ import annotations

import logging
import signal
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_supervisor import supervisor as managed_engine

oom = managed_engine


class TestChildOOMProbe(unittest.TestCase):
    def test_default_off_never_reads_proc_or_opens_events(self):
        with patch.object(oom, "_private_unified_root") as inspect, patch.object(oom.os, "open") as opener:
            self.assertIsNone(oom.ChildOOMProbe.from_env({}))
            self.assertIsNone(oom.ChildOOMProbe.from_env({"SERENA_ENGINE_EXIT_DIAGNOSTICS": "true"}))
            inspect.assert_not_called()
            opener.assert_not_called()

    def test_counter_parser_rejects_malformed_duplicate_or_pressure_only(self):
        invalid = (
            b"oom 77\nmax 81\n", b"oom_kill -1\n", b"oom_kill 1\noom_kill 2\n",
            b"oom_kill 3 lsp\n", b"oom_kill " + b"0" * 2048,
        )
        self.assertTrue(all(oom._oom_kill(data) is None for data in invalid))
        self.assertEqual(oom._oom_kill(b"oom_group_kill 1\noom_kill 3\n"), 3)

    def test_same_open_local_file_counts_only_group_correlation(self):
        env = {"SERENA_ENGINE_EXIT_DIAGNOSTICS": "1"}
        values = [b"oom_kill 3\n", b"oom_kill 4\n", b"oom_kill 2\n"]
        with (
            patch.object(oom, "_private_unified_root", return_value=True),
            patch.object(oom.os, "open", return_value=7),
            patch.object(oom.os, "pread", side_effect=values) as read,
            patch.object(oom.os, "close") as close,
            patch.object(oom, "_read_bounded", return_value=b"0::/\n"),
        ):
            probe = oom.ChildOOMProbe.from_env(env)
            self.assertIsNotNone(probe)
            assert probe is not None
            self.assertEqual(probe.evidence(), "unavailable")
            probe.observe_initial_child(200, already_exited=False)
            self.assertEqual(probe.evidence(), "initial_cgroup_local_oom_kill_counter_increased")
            self.assertEqual(probe.evidence(), "unavailable")
            self.assertTrue(all(call.args[0] == 7 for call in read.call_args_list))
            probe.close()
            probe.close()
            close.assert_called_once_with(7)

    def test_exited_or_different_child_does_not_claim_oom_evidence(self):
        env = {"SERENA_ENGINE_EXIT_DIAGNOSTICS": "1"}
        with (
            patch.object(oom, "_private_unified_root", return_value=True),
            patch.object(oom.os, "open", return_value=9),
            patch.object(oom.os, "close"),
            patch.object(oom.os, "pread", return_value=b"oom_kill 3\n") as sample,
            patch.object(oom, "_read_bounded", return_value=b"0::/other\n") as proc,
        ):
            probe = oom.ChildOOMProbe.from_env(env)
            assert probe is not None
            probe.observe_initial_child(200, already_exited=True)
            proc.assert_not_called()
            probe.observe_initial_child(200, already_exited=False)
            self.assertEqual(probe.evidence(), "unavailable")
            self.assertEqual(sample.call_count, 1)
            probe.close()

    def test_bad_namespace_never_opens_events(self):
        env = {"SERENA_ENGINE_EXIT_DIAGNOSTICS": "1"}
        with (
            patch.object(oom, "_read_bounded", return_value=b"0::/other\n"),
            patch.object(oom.os, "open") as opener,
        ):
            probe = oom.ChildOOMProbe.from_env(env)
            assert probe is not None
            self.assertEqual(probe.evidence(), "unavailable")
            opener.assert_not_called()


class TestSupervisorSignalEvidence(unittest.IsolatedAsyncioTestCase):
    async def test_intent_and_syscall_outcome_are_distinct(self):
        proc = SimpleNamespace(pid=99, stdin=None, wait=AsyncMock())
        with (
            patch.object(managed_engine.os, "killpg") as kill,
            self.assertLogs(managed_engine.LOGGER, level=logging.WARNING) as logs,
        ):
            await managed_engine.terminate(proc, correlation="test-correlation")
        kill.assert_called_once_with(99, signal.SIGKILL)
        self.assertIn("action=sigkill_requested", logs.output[0])
        self.assertIn("action=sigkill_syscall_accepted", logs.output[1])
        proc.wait.assert_awaited_once()

    async def test_missing_group_not_reported_as_delivered(self):
        proc = SimpleNamespace(pid=99, stdin=None, wait=AsyncMock())
        with (
            patch.object(managed_engine.os, "killpg", side_effect=ProcessLookupError),
            self.assertLogs(managed_engine.LOGGER, level=logging.WARNING) as logs,
        ):
            await managed_engine.terminate(proc, correlation="test-correlation")
        self.assertIn("action=process_group_absent", logs.output[1])
        self.assertNotIn("sigkill_syscall_accepted", "\n".join(logs.output))
        proc.wait.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
