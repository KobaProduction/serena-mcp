"""Private multi-project stdio manager for the KobaProduction Serena fork.

No MCP tools or agent authorization are implemented here. Only the Rust Hand,
with access to the private state volume and the same Unix UID, may open a
fixed catalog/project session. Closing the transport closes its entire group.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import os
import re
import signal
import socket
import stat
import struct
import tempfile
import uuid
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

MAX_HEADER = 8192
MAX_MESSAGE = 16 * 1024 * 1024
SOCKET_NAME = ".engine.sock"
PROJECT_ID = re.compile(r"[a-z][a-z0-9_-]{0,62}\Z")
SESSION_ID = re.compile(r"[0-9a-f]{32}\Z")
LOGGER = logging.getLogger(__name__)


PREFIX = b"SERENA_MANAGED_EVENT "
LANGUAGES = {"python", "rust", "typescript", "javascript", "go", "java", "other"}
REASONS = {"missing_executable", "permission", "timeout", "process_exit", "os_error", "unclassified"}
EVENTS = {
    f"lsp_start_failure language={language} reason={reason}".encode()
    for language in LANGUAGES
    for reason in REASONS
} | {b"tool_failure reason=rejected", b"tool_failure reason=unclassified"}


_FLAG = "SERENA_ENGINE_EXIT_DIAGNOSTICS"
_CGROUP_DIR = Path("/sys/fs/cgroup")
_EVENTS = _CGROUP_DIR / "memory.events.local"
_PROC = Path("/proc")
_MOUNT_LIMIT = 32768
_COUNTER_LIMIT = 1024
_UNAVAILABLE = "unavailable"


def _read_bounded(path: Path, limit: int) -> bytes:
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError("unexpected procfs size")
    return data


def _private_unified_root() -> bool:
    if _read_bounded(_PROC / "self/cgroup", 128) != b"0::/\n":
        return False
    matches = []
    for line in _read_bounded(_PROC / "self/mountinfo", _MOUNT_LIMIT).splitlines():
        left, separator, right = line.partition(b" - ")
        fields = left.split()
        if separator and len(fields) >= 5 and fields[4] == b"/sys/fs/cgroup":
            matches.append(right.split()[:1])
    return matches == [[b"cgroup2"]]


def _oom_kill(data: bytes) -> int | None:
    if len(data) > _COUNTER_LIMIT:
        return None
    entries = []
    for line in data.splitlines():
        fields = line.split()
        if fields[:1] == [b"oom_kill"]:
            entries.append(fields[1:])
    if len(entries) != 1 or len(entries[0]) != 1:
        return None
    [value] = entries[0]
    return int(value) if 0 < len(value) <= 20 and value.isdigit() else None


class ChildOOMProbe:
    """The counter is local to a group, not a way to identify a killed PID."""

    def __init__(self) -> None:
        self._fd: int | None = None
        self._baseline: int | None = None
        self._initial_membership = False

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> ChildOOMProbe | None:
        if env.get(_FLAG) != "1":
            return None
        probe = cls()
        try:
            if _private_unified_root():
                probe._fd = os.open(_EVENTS, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
                probe._baseline = probe._sample()
        except (OSError, ValueError):
            probe.close()
        return probe

    def observe_initial_child(self, pid: int, already_exited: bool) -> None:
        if self._baseline is None or already_exited or not isinstance(pid, int) or pid <= 0:
            return
        try:
            self._initial_membership = _read_bounded(_PROC / str(pid) / "cgroup", 128) == b"0::/\n"
        except (OSError, ValueError):
            self._initial_membership = False

    def _sample(self) -> int | None:
        if self._fd is None:
            return None
        return _oom_kill(os.pread(self._fd, _COUNTER_LIMIT + 1, 0))

    def evidence(self) -> str:
        # Never inspect a reaped PID. Comparison uses the same open local cgroup file.
        if self._baseline is None or not self._initial_membership:
            return _UNAVAILABLE
        try:
            current = self._sample()
        except (OSError, ValueError):
            return _UNAVAILABLE
        if current is None or current < self._baseline:
            return _UNAVAILABLE
        if current > self._baseline:
            return "initial_cgroup_local_oom_kill_counter_increased"
        return "initial_cgroup_local_oom_kill_counter_unchanged"

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            with suppress(OSError):
                os.close(fd)


def emit_managed_diagnostic(event: str) -> None:
    if os.environ.get("SERENA_MANAGED_DIAGNOSTICS") != "1":
        return
    encoded = event.encode()
    if encoded in EVENTS:
        try:
            os.write(2, PREFIX + encoded + b"\n")
        except OSError:
            pass


def diagnostic_reason(error: Exception) -> str:
    current: BaseException | None = error
    for _ in range(4):
        if current is None:
            break
        if isinstance(current, FileNotFoundError):
            return "missing_executable"
        if isinstance(current, PermissionError):
            return "permission"
        if isinstance(current, TimeoutError):
            return "timeout"
        if isinstance(current, ChildProcessError):
            return "process_exit"
        if isinstance(current, OSError):
            return "os_error"
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return "unclassified"


class Rejected(Exception):
    """Fixed, safe pre-dispatch rejection code."""


def protected(path: Path, *, sticky: bool = False) -> bool:
    info = path.lstat()
    return (
        not stat.S_ISLNK(info.st_mode) and info.st_uid == 0 and (bool(info.st_mode & stat.S_ISVTX) if sticky else not info.st_mode & 0o022)
    )


def configure(workspace: Path, home: Path, required: bool) -> bool:
    source = workspace / "toolchains/serena/serena_config.yml"
    if not source.is_file():
        if required:
            raise Rejected("tools_unprovisioned")
        return False
    if not protected(workspace, sticky=True) or not all(
        protected(path)
        for path in (
            workspace / "toolchains",
            workspace / "toolchains/bin",
            workspace / "toolchains/serena",
            source,
        )
    ):
        raise Rejected("tools_unprotected")
    fd, temporary = tempfile.mkstemp(prefix=".config-", dir=home)
    try:
        with os.fdopen(fd, "wb") as target, source.open("rb") as original:
            data = original.read(1024 * 1024 + 1)
            if len(data) > 1024 * 1024:
                raise RuntimeError("operator config too large")
            target.write(data)
        os.replace(temporary, home / "serena_config.yml")
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return True


@dataclass
class Session:
    project_id: str
    folder: Path | None
    closed: asyncio.Event
    child: asyncio.subprocess.Process | None = None
    cleanup_failed: bool = False
    cleanup_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    diagnostic_correlation: str | None = None


class Engine:
    def __init__(self, workspace: Path, state: Path, command: Path, limit: int) -> None:
        self.workspace = workspace.resolve(strict=True)
        self.state = state.resolve(strict=True)
        if not command.is_absolute() or not command.is_file() or not os.access(command, os.X_OK):
            raise RuntimeError("Serena executable unavailable")
        self.command = command
        self.limit = limit
        self.sessions: dict[str, Session] = {}
        self.handlers: set[asyncio.Task[None]] = set()
        self.instance = uuid.uuid4().hex
        self.closing = False
        self.ready = asyncio.Event()

    def project(self, project: object) -> tuple[str, Path | None]:
        if project is None:
            return ".catalog", None
        if not isinstance(project, dict) or set(project) != {"project_id", "folder"}:
            raise Rejected("invalid_project")
        selected = cast(dict[str, object], project)
        pid, raw_folder = selected["project_id"], selected["folder"]
        if not isinstance(pid, str) or not PROJECT_ID.fullmatch(pid):
            raise Rejected("invalid_project")
        if not isinstance(raw_folder, str) or not raw_folder or len(raw_folder) > 4096:
            raise Rejected("invalid_project")
        try:
            folder = (self.workspace / raw_folder).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise Rejected("invalid_folder") from exc
        if not folder.is_relative_to(self.workspace) or not folder.is_dir():
            raise Rejected("invalid_folder")
        return pid, folder

    def admit(self, request: dict[str, object]) -> tuple[str, Session]:
        if set(request) != {"v", "op", "session", "project"}:
            raise Rejected("invalid_request")
        sid = request["session"]
        if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
            raise Rejected("invalid_request")
        pid, folder = self.project(request["project"])
        if (
            self.closing
            or sid in self.sessions
            or any(s.project_id == pid or (folder is not None and s.folder == folder) for s in self.sessions.values())
        ):
            raise Rejected("busy")
        if folder is not None and self.limit and sum(s.folder is not None for s in self.sessions.values()) >= self.limit:
            raise Rejected("busy")
        session = Session(pid, folder, asyncio.Event())
        self.sessions[sid] = session
        return sid, session

    async def recover_closed_project(self, project_id: str) -> None:
        stale = next(
            ((sid, session) for sid, session in self.sessions.items() if session.project_id == project_id),
            None,
        )
        if stale is None:
            return

        sid, session = stale
        if session.closed.is_set() and session.cleanup_failed:
            await self.cleanup(sid, session, session.child)
            if self.sessions.get(sid) is session:
                raise RuntimeError("engine cleanup failed")

    def launch_args(self, session: Session) -> tuple[list[str], dict[str, str]]:
        home = self.state / session.project_id
        home.mkdir(mode=0o700, exist_ok=True)
        if home.is_symlink() or home.resolve(strict=True).parent != self.state:
            raise RuntimeError("invalid private home")
        home.chmod(0o700)
        provisioned = configure(self.workspace, home, session.folder is not None)
        path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
        if provisioned:
            path = str(self.workspace / "toolchains/bin") + ":" + path
        args = [
            str(self.command),
            "start-mcp-server",
            "--transport",
            "stdio",
            "--context",
            "desktop-app",
            "--agent-interface",
            "tools",
            "--enable-web-dashboard",
            "false",
        ]
        if session.folder is not None:
            args += ["--project", str(session.folder)]
        env = {
            "PATH": path,
            "HOME": str(home),
            "SERENA_HOME": str(home),
            "SERENA_DOCKER": "1",
            "GOTOOLCHAIN": "local",
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
            "SERENA_MANAGED_DIAGNOSTICS": "1",
        }
        return args, env

    async def spawn(self, session: Session) -> asyncio.subprocess.Process:
        args, env = self.launch_args(session)
        # Shield spawn: if shutdown arrives during creation, reap the owned
        # group before propagating cancellation.
        pending = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *args,
                cwd=self.workspace,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=MAX_MESSAGE + 1,
            )
        )
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            child = await pending
            session.child = child
            await terminate_for_session(child, session)
            raise

    async def cleanup(
        self,
        sid: str,
        session: Session,
        child: asyncio.subprocess.Process | None,
    ) -> None:
        async with session.cleanup_lock:
            if self.sessions.get(sid) is not session:
                return

            child = child if child is not None else session.child
            if session.cleanup_failed and child is None:
                raise RuntimeError("engine cleanup handle unavailable")

            try:
                if child is not None:
                    await terminate_for_session(child, session)
            except asyncio.CancelledError:
                session.cleanup_failed = True
                raise
            except (OSError, TimeoutError):
                session.cleanup_failed = True
            except Exception:
                session.cleanup_failed = True
                raise
            else:
                session.cleanup_failed = False
                session.child = None
                self.sessions.pop(sid, None)
            finally:
                session.closed.set()

    async def start_session(
        self,
        request: dict[str, object],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if set(request) != {"v", "op", "session", "project"}:
            raise Rejected("invalid_request")
        sid = request["session"]
        if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
            raise Rejected("invalid_request")

        project_id, _ = self.project(request["project"])
        await self.recover_closed_project(project_id)
        sid, session = self.admit(request)
        child: asyncio.subprocess.Process | None = None
        correlation = uuid.uuid4().hex[:12]
        probe: ChildOOMProbe | None = None
        try:
            probe = ChildOOMProbe.from_env(os.environ)
            if probe is not None:
                session.diagnostic_correlation = correlation
            try:
                child = await self.spawn(session)
            except (OSError, RuntimeError, TimeoutError) as error:
                LOGGER.warning("Serena child startup failed correlation=%s reason=%s", correlation, diagnostic_reason(error))
                raise
            session.child = child
            if probe is not None:
                probe.observe_initial_child(child.pid, child.returncode is not None)
            await reply(writer, {"ok": True, "instance": self.instance})
            # After admission the connection contains only upstream MCP frames.
            # Do not send control errors or retry an operation on this stream.
            with suppress(OSError, ValueError, TimeoutError):
                await bridge(child, reader, writer, correlation, probe)
        finally:
            try:
                if probe is not None:
                    probe.close()
            finally:
                await self.cleanup(sid, session, child)

    async def dispatch(
        self,
        request: dict[str, object],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        operation = request.get("op")
        if operation == "health" and set(request) == {"v", "op"}:
            await reply(writer, {"ok": not self.closing, "instance": self.instance})
        elif operation == "wait" and set(request) == {"v", "op", "session"}:
            waiting = request["session"]
            if not isinstance(waiting, str) or not SESSION_ID.fullmatch(waiting):
                raise Rejected("invalid_request")
            current = self.sessions.get(waiting)
            if current is not None:
                await asyncio.wait_for(current.closed.wait(), 10)
                if current.cleanup_failed:
                    await self.cleanup(waiting, current, current.child)
                    if self.sessions.get(waiting) is current:
                        raise RuntimeError("engine cleanup failed")
            await reply(writer, {"ok": True})
        elif operation == "start":
            await self.start_session(request, reader, writer)
        else:
            raise Rejected("invalid_request")

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self.handlers.add(task)
        try:
            if not authorized_peer(writer):
                return
            request = await asyncio.wait_for(read_header(reader), 5)
            await self.dispatch(request, reader, writer)
        except Rejected as exc:
            await safe_reply(writer, {"ok": False, "reason": str(exc)})
        except (ValueError, UnicodeError, TypeError, asyncio.IncompleteReadError):
            await safe_reply(writer, {"ok": False, "reason": "invalid_request"})
        except (OSError, RuntimeError, TimeoutError):
            await safe_reply(writer, {"ok": False, "reason": "engine_failure"})
        finally:
            writer.close()
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 2)
            self.handlers.discard(task)

    async def serve(self, stop: asyncio.Event) -> None:
        path = self.state / SOCKET_NAME
        # A second engine cannot unlink a live socket or access the same homes.
        lockfd = os.open(self.state / ".engine.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if path.exists() or path.is_symlink():
                info = path.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    raise RuntimeError("unexpected engine socket entry")
                path.unlink()
            old_umask = os.umask(0o177)
            try:
                server = await asyncio.start_unix_server(
                    self.handle,
                    path=path,
                    limit=MAX_MESSAGE + 1,
                )
                path.chmod(0o600)
                self.ready.set()
            finally:
                os.umask(old_umask)
            try:
                async with server:
                    await stop.wait()
            finally:
                self.closing = True
                self.ready.clear()
                tasks = list(self.handlers)
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                path.unlink(missing_ok=True)
        finally:
            os.close(lockfd)


def authorized_peer(writer: asyncio.StreamWriter) -> bool:
    peer = writer.get_extra_info("socket")
    if peer is None:
        return False
    credentials = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    return bool(struct.unpack("3i", credentials)[1] == os.getuid())


async def read_header(reader: asyncio.StreamReader) -> dict[str, object]:
    raw = bytearray()
    for _ in range(MAX_HEADER):
        byte = await reader.readexactly(1)
        if byte == b"\n":
            request = json.loads(raw)
            if not isinstance(request, dict) or request.get("v") != 1:
                raise Rejected("invalid_request")
            return request
        raw += byte
    raise Rejected("invalid_request")


async def terminate_for_session(child: asyncio.subprocess.Process, session: Session) -> None:
    if session.diagnostic_correlation is None:
        await terminate(child)
    else:
        await terminate(child, correlation=session.diagnostic_correlation)


async def terminate(child: asyncio.subprocess.Process, *, correlation: str | None = None) -> None:
    if correlation is not None:
        LOGGER.warning("Serena supervisor signal correlation=%s action=sigkill_requested", correlation)
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        if correlation is not None:
            LOGGER.warning("Serena supervisor signal correlation=%s action=process_group_absent", correlation)
    else:
        if correlation is not None:
            LOGGER.warning("Serena supervisor signal correlation=%s action=sigkill_syscall_accepted", correlation)
    if child.stdin is not None:
        child.stdin.close()
    await asyncio.wait_for(child.wait(), 5)


async def bridge(
    child: asyncio.subprocess.Process,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    correlation: str,
    probe: ChildOOMProbe | None = None,
) -> None:
    assert child.stdin is not None and child.stdout is not None and child.stderr is not None
    diagnostics = asyncio.create_task(drain_diagnostics(child.stderr, correlation))
    to_child = asyncio.create_task(relay(reader, child.stdin))
    to_caller = asyncio.create_task(relay(child.stdout, writer))
    try:
        # Either transport closing ends this session; no replay is permitted.
        finished, _ = await asyncio.wait((to_child, to_caller), return_when=asyncio.FIRST_COMPLETED)
        caller_closed = to_child in finished and not to_child.cancelled() and to_child.exception() is None
        if caller_closed:
            return

        if to_caller in finished and not to_caller.cancelled():
            failure = to_caller.exception()
            if isinstance(failure, ValueError):
                reason = "invalid_upstream_frame"
            elif failure is not None:
                reason = "caller_output_io"
            else:
                # The child may have exited just before its pipe reached EOF.
                with suppress(TimeoutError):
                    await asyncio.wait_for(child.wait(), 0.2)
                code = child.returncode
                if code == -signal.SIGKILL:
                    reason = "child_sigkill"
                    if probe is not None:
                        LOGGER.warning("Serena child exit evidence correlation=%s memory=%s", correlation, probe.evidence())
                elif code is None:
                    reason = "child_output_eof"
                elif code < 0:
                    reason = "child_signaled"
                elif code > 0:
                    reason = "child_nonzero_exit"
                else:
                    reason = "child_clean_exit"
            LOGGER.error("Serena stdio session ended abnormally: %s correlation=%s", reason, correlation)
        elif to_child in finished and not to_child.cancelled():
            failure = to_child.exception()
            if isinstance(failure, ValueError):
                LOGGER.warning("Serena stdio session rejected invalid caller frame")
            elif failure is not None:
                LOGGER.error("Serena stdio session lost child input transport")
    finally:
        to_child.cancel()
        to_caller.cancel()
        await asyncio.gather(to_child, to_caller, return_exceptions=True)
        with suppress(TimeoutError):
            await asyncio.wait_for(diagnostics, 0.1)


async def drain_diagnostics(reader: asyncio.StreamReader, correlation: str) -> None:
    pending = b""
    oversized = False
    emitted = 0
    while chunk := await reader.read(4096):
        parts = chunk.split(b"\n")
        for part in parts[:-1]:
            line = pending + part
            if not oversized and len(line) <= 128 and line.startswith(PREFIX):
                event = line[len(PREFIX) :]
                if event in EVENTS and emitted < 16:
                    LOGGER.warning("Serena diagnostic correlation=%s %s", correlation, event.decode("ascii"))
                    emitted += 1
            pending = b""
            oversized = False
        pending += parts[-1]
        if len(pending) > 128:
            pending = b""
            oversized = True


async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while line := await reader.readline():
        if len(line) > MAX_MESSAGE or not line.endswith(b"\n"):
            raise ValueError("invalid MCP frame")
        writer.write(line)
        await writer.drain()


async def reply(writer: asyncio.StreamWriter, body: dict[str, object]) -> None:
    writer.write(json.dumps(body, separators=(",", ":")).encode() + b"\n")
    await asyncio.wait_for(writer.drain(), 5)


async def safe_reply(writer: asyncio.StreamWriter, body: dict[str, object]) -> None:
    with suppress(OSError, TimeoutError):
        await reply(writer, body)


async def check(state: Path) -> None:
    reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(state / SOCKET_NAME), 2)
    try:
        await reply(writer, {"v": 1, "op": "health"})
        value = json.loads(await asyncio.wait_for(reader.readline(), 2))
        if not isinstance(value, dict) or value.get("ok") is not True:
            raise RuntimeError("engine not ready")
    finally:
        writer.close()
        await writer.wait_closed()


def build_engine(state: Path, command: Path) -> Engine:
    limit = int(os.environ.get("SERENA_MAX_PROCESSES", "0"))
    if not 0 <= limit <= 64:
        raise RuntimeError("invalid engine process limit")
    state.mkdir(parents=True, exist_ok=True)
    info = state.lstat()
    if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise RuntimeError("invalid engine state owner")
    workspace = Path(os.environ.get("SERVER_MOUNT_PATH", "/workspace"))
    return Engine(workspace, state, command, limit)


async def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    # Operator-controlled executable, never supplied by a Hand request.
    parser.add_argument("--command", type=Path, default=Path("/opt/serena/.venv/bin/serena"))
    args = parser.parse_args()
    state = Path(os.environ.get("SERENA_STATE_ROOT", "/var/lib/briareus/serena"))
    if args.check:
        await check(state)
        return
    engine = await asyncio.to_thread(build_engine, state, args.command)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await engine.serve(stop)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (OSError, RuntimeError, ValueError, TimeoutError):
        # Never log executable arguments, workspace paths, MCP frames or config.
        raise SystemExit("Serena engine unavailable") from None
