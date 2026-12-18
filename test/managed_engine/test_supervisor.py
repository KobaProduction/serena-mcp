"""Private engine admission, socket ownership, and lifecycle contracts."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[2] / "src/serena/managed_engine.py"
SPEC = importlib.util.spec_from_file_location("serena_engine_supervisor", MODULE)
assert SPEC is not None and SPEC.loader is not None
supervisor = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = supervisor
SPEC.loader.exec_module(supervisor)


class EngineContracts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="serena-engine-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workspace = self.root / "workspace"
        self.state = self.root / "state"
        self.workspace.mkdir()
        self.state.mkdir(mode=0o700)
        (self.workspace / "alpha").mkdir()
        (self.workspace / "beta").mkdir()
        self.engine = supervisor.Engine(self.workspace, self.state, Path(sys.executable), 1)
        self.stop = asyncio.Event()
        self.job = asyncio.create_task(self.engine.serve(self.stop))
        await asyncio.wait_for(self.engine.ready.wait(), 3)

    async def asyncTearDown(self) -> None:
        self.stop.set()
        await asyncio.wait_for(self.job, 5)

    async def request(self, body: dict[str, object]) -> dict[str, object]:
        reader, writer = await asyncio.open_unix_connection(self.state / supervisor.SOCKET_NAME)
        try:
            writer.write(json.dumps(body).encode() + b"\n")
            await writer.drain()
            value = json.loads(await asyncio.wait_for(reader.readline(), 3))
            assert isinstance(value, dict)
            return value
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_diagnostics_keep_only_bounded_classified_events(self) -> None:
        stream = asyncio.StreamReader()
        valid = b"SERENA_MANAGED_EVENT lsp_start_failure language=python reason=missing_executable\n"
        stream.feed_data(b"raw trace: /private/example auth=sentinel\n")
        stream.feed_data(b"x" * 8192 + valid)
        stream.feed_data(valid[:20])
        stream.feed_data(valid[20:] + valid * 20)
        stream.feed_data(b"SERENA_MANAGED_EVENT tool_failure reason=sentinel\n")
        stream.feed_eof()
        with self.assertLogs(supervisor.LOGGER, level="WARNING") as logs:
            await supervisor.drain_diagnostics(stream, "test-correlation")
        self.assertEqual(len(logs.output), 16)
        for entry in logs.output:
            self.assertTrue(entry.endswith("correlation=test-correlation lsp_start_failure language=python reason=missing_executable"))

    async def test_health_socket_and_single_owner(self) -> None:
        path = self.state / supervisor.SOCKET_NAME
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(path.stat().st_uid, os.getuid())
        self.assertEqual(
            await self.request({"v": 1, "op": "health"}),
            {"ok": True, "instance": self.engine.instance},
        )
        other = supervisor.Engine(self.workspace, self.state, Path(sys.executable), 1)
        with self.assertRaises(BlockingIOError):
            await other.serve(asyncio.Event())
        self.assertEqual(
            await self.request({"v": 1, "op": "health"}),
            {"ok": True, "instance": self.engine.instance},
        )

    async def test_invalid_headers_and_project_escape(self) -> None:
        sid = "a" * 32
        request = {"v": 1, "op": "start", "session": sid, "project": None}
        self.assertEqual(
            await self.request({**request, "command": "/bin/sh"}),
            {"ok": False, "reason": "invalid_request"},
        )
        for project in (
            {"project_id": "../alpha", "folder": "alpha"},
            {"project_id": ".catalog", "folder": "alpha"},
            {"project_id": "alpha", "folder": "alpha", "command": "/bin/sh"},
        ):
            self.assertEqual(
                await self.request({**request, "project": project}),
                {"ok": False, "reason": "invalid_project"},
            )
        (self.workspace / "escape").symlink_to(self.root)
        for folder in ("/", "escape", "../"):
            self.assertEqual(
                await self.request({**request, "project": {"project_id": "alpha", "folder": folder}}),
                {"ok": False, "reason": "invalid_folder"},
            )
        self.assertFalse(self.engine.sessions)

    async def test_duplicate_project_folder_and_capacity_are_rejected(self) -> None:
        req = {
            "v": 1,
            "op": "start",
            "session": "a" * 32,
            "project": {"project_id": "alpha", "folder": "alpha"},
        }
        sid, session = self.engine.admit(req)
        for project in (
            {"project_id": "alpha", "folder": "beta"},
            {"project_id": "other", "folder": "alpha"},
            {"project_id": "beta", "folder": "beta"},
        ):
            with self.assertRaisesRegex(supervisor.Rejected, "^busy$"):
                self.engine.admit({**req, "session": "b" * 32, "project": project})
        await self.engine.cleanup(sid, session, None)
        self.assertEqual(await self.request({"v": 1, "op": "wait", "session": sid}), {"ok": True})
        self.assertFalse(self.engine.sessions)

    async def test_unprovisioned_project_does_not_dispatch(self) -> None:
        response = await self.request(
            {
                "v": 1,
                "op": "start",
                "session": "c" * 32,
                "project": {"project_id": "alpha", "folder": "alpha"},
            }
        )
        self.assertEqual(response, {"ok": False, "reason": "tools_unprovisioned"})
        self.assertFalse(self.engine.sessions)


if __name__ == "__main__":
    unittest.main()
