"""Independent project sessions over one private fork-owned socket."""

import asyncio
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MODULE = Path(__file__).resolve().parents[2] / "src/serena/managed_engine.py"
SPEC = importlib.util.spec_from_file_location("serena_managed_engine_multi_test", MODULE)
assert SPEC is not None and SPEC.loader is not None
managed = importlib.util.module_from_spec(SPEC)
import sys

sys.modules[SPEC.name] = managed
SPEC.loader.exec_module(managed)


class MultiProjectContracts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="serena-managed-projects-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        for name in ("alpha", "beta", "gamma"):
            (self.workspace / name).mkdir()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        peer = Path(__file__).with_name("stdio_peer.py")
        self.engine = managed.Engine(self.workspace, self.state, peer, 0)
        self.stop = asyncio.Event()
        self.provision = mock.patch.object(managed, "configure", return_value=True)
        self.provision.start()
        self.addCleanup(self.provision.stop)
        self.serve = asyncio.create_task(self.engine.serve(self.stop))
        await asyncio.wait_for(self.engine.ready.wait(), 4)

    async def asyncTearDown(self) -> None:
        self.stop.set()
        await asyncio.wait_for(self.serve, 5)

    async def start(self, project: str, session: str):
        reader, writer = await asyncio.open_unix_connection(self.state / managed.SOCKET_NAME)
        request = {
            "v": 1,
            "op": "start",
            "session": session * 32,
            "project": {"project_id": project, "folder": project},
        }
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        reply = json.loads(await asyncio.wait_for(reader.readline(), 5))
        return reader, writer, reply

    async def ping(self, reader, writer, request_id: int) -> dict:
        request = {"jsonrpc": "2.0", "id": request_id, "method": "ping"}
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        result = json.loads(await asyncio.wait_for(reader.readline(), 5))
        return result["result"]

    async def test_parallel_projects_are_isolated_and_reusable(self) -> None:
        a, b = await asyncio.gather(self.start("alpha", "a"), self.start("beta", "b"))
        reader_a, writer_a, ack_a = a
        reader_b, writer_b, ack_b = b
        self.assertTrue(ack_a["ok"] and ack_b["ok"])
        result_a, result_b = await asyncio.gather(self.ping(reader_a, writer_a, 1), self.ping(reader_b, writer_b, 2))
        self.assertEqual(result_a["project"], str(self.workspace / "alpha"))
        self.assertEqual(result_b["project"], str(self.workspace / "beta"))
        self.assertNotEqual(result_a["pid"], result_b["pid"])

        _, duplicate, rejected = await self.start("alpha", "c")
        self.assertEqual(rejected, {"ok": False, "reason": "busy"})
        duplicate.close()
        await duplicate.wait_closed()

        writer_a.close()
        await writer_a.wait_closed()
        wait_reader, wait_writer = await asyncio.open_unix_connection(self.state / managed.SOCKET_NAME)
        wait_writer.write(json.dumps({"v": 1, "op": "wait", "session": "a" * 32}).encode() + b"\n")
        await wait_writer.drain()
        self.assertEqual(json.loads(await asyncio.wait_for(wait_reader.readline(), 5)), {"ok": True})
        wait_writer.close()
        await wait_writer.wait_closed()

        restarted_reader, restarted_writer, ack = await self.start("alpha", "d")
        self.assertTrue(ack["ok"])
        restarted = await self.ping(restarted_reader, restarted_writer, 3)
        self.assertNotEqual(restarted["pid"], result_a["pid"])
        still_running = await self.ping(reader_b, writer_b, 4)
        self.assertEqual(still_running["pid"], result_b["pid"])
        restarted_writer.close()
        writer_b.close()
        await asyncio.gather(restarted_writer.wait_closed(), writer_b.wait_closed())

    async def test_child_failure_logs_classification_but_preserves_the_mcp_error(self) -> None:
        reader, writer, ack = await self.start("alpha", "a")
        self.assertTrue(ack["ok"])
        session = self.engine.sessions["a" * 32]
        request = {"jsonrpc": "2.0", "id": 7, "method": "fixture_startup_failure"}
        message = {"jsonrpc": "2.0", "id": 7, "error": {"code": -32603, "message": "fixture failure"}}
        with self.assertLogs(managed.LOGGER, level="WARNING") as captured:
            writer.write(json.dumps(request).encode() + b"\n")
            await writer.drain()
            self.assertEqual(json.loads(await asyncio.wait_for(reader.readline(), 5)), message)
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(session.closed.wait(), 5)
        self.assertEqual(len(captured.output), 1)
        self.assertRegex(captured.output[0], r"correlation=[0-9a-f]{12} lsp_start_failure language=python reason=missing_executable$")

    async def test_caller_disconnect_is_not_an_upstream_failure(self) -> None:
        _, writer, ack = await self.start("alpha", "a")
        self.assertTrue(ack["ok"])
        session = self.engine.sessions["a" * 32]
        with self.assertNoLogs(managed.LOGGER, level="WARNING"):
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(session.closed.wait(), 5)

    async def test_unexpected_child_exit_has_safe_diagnostic_and_fresh_session(self) -> None:
        reader, writer, ack = await self.start("alpha", "a")
        self.assertTrue(ack["ok"])
        first = await self.ping(reader, writer, 1)
        session = self.engine.sessions["a" * 32]
        assert session.child is not None

        with self.assertLogs(managed.LOGGER, level="ERROR") as captured:
            session.child.kill()
            await asyncio.wait_for(session.closed.wait(), 5)

        diagnostic = "\n".join(captured.output)
        self.assertIn("Serena stdio session ended abnormally: child_sigkill", diagnostic)
        self.assertNotIn(str(self.workspace), diagnostic)
        self.assertNotIn(str(self.state), diagnostic)

        writer.close()
        await writer.wait_closed()
        other_reader, other_writer, recovered = await self.start("alpha", "b")
        self.assertTrue(recovered["ok"])
        second = await self.ping(other_reader, other_writer, 2)
        self.assertNotEqual(first["pid"], second["pid"])
        other_writer.close()
        await other_writer.wait_closed()

    async def test_limit_rejects_third_project_without_disturbing_owners(self) -> None:
        self.engine.limit = 2
        a, b = await asyncio.gather(self.start("alpha", "a"), self.start("beta", "b"))
        self.assertTrue(a[2]["ok"] and b[2]["ok"])
        _, rejected_writer, rejected = await self.start("gamma", "c")
        self.assertEqual(rejected, {"ok": False, "reason": "busy"})
        rejected_writer.close()
        await rejected_writer.wait_closed()
        self.assertEqual((await self.ping(a[0], a[1], 1))["project"], str(self.workspace / "alpha"))
        a[1].close()
        b[1].close()
        await asyncio.gather(a[1].wait_closed(), b[1].wait_closed())

    async def test_cleanup_failure_is_retried_by_wait_before_project_reuse(self) -> None:
        reader, writer, ack = await self.start("alpha", "a")
        self.assertTrue(ack["ok"])
        first = await self.ping(reader, writer, 1)
        original = managed.terminate
        attempts = 0

        async def fail_once(child):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TimeoutError("transient cleanup failure")
            await original(child)

        with mock.patch.object(managed, "terminate", side_effect=fail_once):
            writer.close()
            await writer.wait_closed()
            wait_reader, wait_writer = await asyncio.open_unix_connection(self.state / managed.SOCKET_NAME)
            wait_writer.write(json.dumps({"v": 1, "op": "wait", "session": "a" * 32}).encode() + b"\n")
            await wait_writer.drain()
            self.assertEqual(
                json.loads(await asyncio.wait_for(wait_reader.readline(), 5)),
                {"ok": True},
            )
            wait_writer.close()
            await wait_writer.wait_closed()

            restarted_reader, restarted_writer, restarted_ack = await self.start("alpha", "b")
            self.assertTrue(restarted_ack["ok"])
            restarted = await self.ping(restarted_reader, restarted_writer, 2)
            self.assertNotEqual(restarted["pid"], first["pid"])
            restarted_writer.close()
            await restarted_writer.wait_closed()

    async def test_new_start_recovers_closed_session_after_hand_restart(self) -> None:
        reader, writer, ack = await self.start("alpha", "a")
        self.assertTrue(ack["ok"])
        first = await self.ping(reader, writer, 1)
        original = managed.terminate
        attempts = 0

        async def fail_twice(child):
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                raise TimeoutError("transient cleanup failure")
            await original(child)

        with mock.patch.object(managed, "terminate", side_effect=fail_twice):
            writer.close()
            await writer.wait_closed()
            wait_reader, wait_writer = await asyncio.open_unix_connection(self.state / managed.SOCKET_NAME)
            wait_writer.write(json.dumps({"v": 1, "op": "wait", "session": "a" * 32}).encode() + b"\n")
            await wait_writer.drain()
            self.assertEqual(
                json.loads(await asyncio.wait_for(wait_reader.readline(), 5)),
                {"ok": False, "reason": "engine_failure"},
            )
            wait_writer.close()
            await wait_writer.wait_closed()

            restarted_reader, restarted_writer, restarted_ack = await self.start("alpha", "b")
            self.assertTrue(restarted_ack["ok"])
            restarted = await self.ping(restarted_reader, restarted_writer, 2)
            self.assertNotEqual(restarted["pid"], first["pid"])
            restarted_writer.close()
            await restarted_writer.wait_closed()

    async def test_persistent_cleanup_failure_fences_project_until_recovered(self) -> None:
        reader, writer, ack = await self.start("alpha", "a")
        self.assertTrue(ack["ok"])
        first = await self.ping(reader, writer, 1)
        writer.close()

        with mock.patch.object(managed, "terminate", side_effect=TimeoutError("cleanup not confirmed")):
            await writer.wait_closed()
            wait_reader, wait_writer = await asyncio.open_unix_connection(self.state / managed.SOCKET_NAME)
            wait_writer.write(json.dumps({"v": 1, "op": "wait", "session": "a" * 32}).encode() + b"\n")
            await wait_writer.drain()
            self.assertEqual(
                json.loads(await asyncio.wait_for(wait_reader.readline(), 5)),
                {"ok": False, "reason": "engine_failure"},
            )
            wait_writer.close()
            await wait_writer.wait_closed()

            _, denied_writer, rejected = await self.start("alpha", "b")
            self.assertEqual(rejected, {"ok": False, "reason": "engine_failure"})
            denied_writer.close()
            await denied_writer.wait_closed()

        new_reader, new_writer, recovered = await self.start("alpha", "c")
        self.assertTrue(recovered["ok"])
        second = await self.ping(new_reader, new_writer, 2)
        self.assertNotEqual(first["pid"], second["pid"])
        new_writer.close()
        await new_writer.wait_closed()


if __name__ == "__main__":
    unittest.main()
