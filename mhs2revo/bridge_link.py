"""The transport: a long-lived revo-bridge subprocess, spoken to in JSON lines.

revo-bridge (3DViewer fork, `src/csbridge/`) owns the Revopoint SDK; this module owns
the process. It knows the bridge's framing - one JSON object per line, requests
`{"id", "cmd", "args"}`, replies `{"id", "ok", "result" | "error"}`, unsolicited
`{"event", ...}` lines - and nothing about MCP or about what the commands mean. The
protocol reference is `3DViewer/src/csbridge/README.md`.

Same shape as mhs2core's GrblLink:

- **One request in flight** (`_cmd_lock`). The bridge handles one request at a time
  anyway; serializing here keeps replies and callers matched, and ids make a late
  reply to an abandoned request harmless (it is dropped, never handed to the next
  caller - the "consume your own reply" rule, enforced by id rather than by order).
- **Restarts on its own.** If the process exits, or a request times out (the SDK
  call it was stuck in can't be interrupted from outside), the process is killed and
  restarted with backoff (`RESTART_BACKOFF`). The in-flight request fails with
  `BridgeLinkError`; callers don't recreate the link. The camera connection lives in
  the bridge process, so a restart loses it - `on_restart` tells the owner to
  reconnect.
- Events (hot-plug, alarms) are delivered through `on_event` from the reader task.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import os
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

logger = logging.getLogger("mhs2revo.bridge")

SUPPORTED_PROTOCOL = 1
READY_TIMEOUT_S = 20.0
DEFAULT_REQUEST_TIMEOUT_S = 30.0
SHUTDOWN_TIMEOUT_S = 5.0
RESTART_BACKOFF = (0.5, 1.0, 2.0, 5.0)
# a single reply can carry a full capabilities list; well under this in practice
MAX_LINE_BYTES = 16 * 1024 * 1024

EventHandler = Callable[[dict], Awaitable[None]]
RestartHandler = Callable[[], Awaitable[None]]


class BridgeLinkError(ConnectionError):
    """The bridge process isn't available: not started, died, or timed out."""


class BridgeError(RuntimeError):
    """The bridge answered, with an error reply (`"ok": false`)."""

    def __init__(self, cmd: str, error: dict):
        self.cmd = cmd
        self.code: str = error.get("code", "UNKNOWN")
        self.message: str = error.get("message", "")
        self.sdk_code: int | None = error.get("sdk_code")
        self.sdk_error: str | None = error.get("sdk_error")
        detail = f" [{self.sdk_error}]" if self.sdk_error else ""
        super().__init__(f"{cmd}: {self.code}: {self.message}{detail}")


class BridgeLink:
    def __init__(
        self,
        argv: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        on_event: EventHandler | None = None,
        on_restart: RestartHandler | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT_S,
    ):
        self.argv = list(argv)
        self.env = env
        self.on_event = on_event
        self.on_restart = on_restart
        self.request_timeout = request_timeout

        self.ready: dict | None = None  # the bridge's ready event: versions
        self.restarts = 0
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None
        self._stderr_reader: asyncio.Task | None = None
        self._supervisor: asyncio.Task | None = None
        self._ready_future: asyncio.Future | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._ids = itertools.count(1)
        self._cmd_lock = asyncio.Lock()
        self._closing = False
        self._exited = asyncio.Event()

    # ------------------------------------------------------------------ lifecycle

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and self.ready is not None

    async def start(self) -> dict:
        """Spawn the bridge and wait for its ready event. Raises BridgeLinkError if it
        can't be started or doesn't speak a supported protocol version."""
        self._closing = False
        await self._spawn()
        self._supervisor = asyncio.create_task(self._supervise())
        return self.ready

    async def _spawn(self) -> None:
        self.ready = None
        self._exited = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._ready_future = loop.create_future()
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self.argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self.env,
                limit=MAX_LINE_BYTES,
            )
        except OSError as e:
            raise BridgeLinkError(f"could not start revo-bridge ({self.argv[0]}): {e}") from e

        self._reader = asyncio.create_task(self._read_stdout(self._proc))
        self._stderr_reader = asyncio.create_task(self._read_stderr(self._proc))
        try:
            ready = await asyncio.wait_for(asyncio.shield(self._ready_future), READY_TIMEOUT_S)
        except asyncio.TimeoutError:
            await self._kill()
            raise BridgeLinkError(f"revo-bridge sent no ready event within {READY_TIMEOUT_S:g}s") from None
        except BridgeLinkError:
            await self._kill()
            raise

        if ready.get("protocol") != SUPPORTED_PROTOCOL:
            await self._kill()
            raise BridgeLinkError(
                f"revo-bridge speaks protocol {ready.get('protocol')!r}; this mhs2revo "
                f"supports {SUPPORTED_PROTOCOL}"
            )
        self.ready = ready
        logger.info(
            "revo-bridge %s up (SDK %s)", ready.get("bridge_version"), ready.get("sdk_version")
        )

    async def close(self) -> None:
        """Ask the bridge to shut down (it stops streaming and releases the camera),
        then make sure the process is gone. Does not restart it. If this is cancelled
        part way, the process is killed instead of left running."""
        try:
            await self._close()
        except asyncio.CancelledError:
            self._hard_stop()
            raise

    def _hard_stop(self) -> None:
        self._closing = True
        for task in (self._supervisor, self._reader, self._stderr_reader):
            if task is not None and not task.done():
                task.cancel()
        proc = self._proc
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        self._close_transport(proc)
        self._fail_pending("revo-bridge closed")

    async def _close(self) -> None:
        self._closing = True
        if self._supervisor is not None:
            self._supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._supervisor
            self._supervisor = None
        if self._proc is not None and self._proc.returncode is None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._request_unlocked("shutdown", {}), SHUTDOWN_TIMEOUT_S)
            with contextlib.suppress(Exception):
                self._proc.stdin.close()
            try:
                await asyncio.wait_for(self._proc.wait(), SHUTDOWN_TIMEOUT_S)
            except asyncio.TimeoutError:
                await self._kill()
        await self._cancel_readers()
        self._close_transport(self._proc)
        self._fail_pending("revo-bridge closed")

    async def _kill(self) -> None:
        proc = self._proc
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), SHUTDOWN_TIMEOUT_S)
        await self._cancel_readers()
        self._close_transport(proc)

    @staticmethod
    def _close_transport(proc: asyncio.subprocess.Process | None) -> None:
        # The readers were cancelled before reaching end-of-file, so the pipe
        # transports were never closed; on Windows they then complain from __del__
        # after the loop is gone. asyncio.subprocess.Process has no public close().
        transport = getattr(proc, "_transport", None)
        if transport is not None:
            transport.close()

    async def _cancel_readers(self) -> None:
        current = asyncio.current_task()
        for task in (self._reader, self._stderr_reader):
            if task is not None and task is not current and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def _supervise(self) -> None:
        """Restart the bridge whenever it exits, until close()."""
        while not self._closing:
            await self._exited.wait()
            if self._closing:
                return
            code = self._proc.returncode if self._proc else None
            logger.warning("revo-bridge exited (code %s); restarting", code)
            for attempt in itertools.count():
                if self._closing:
                    return
                await asyncio.sleep(RESTART_BACKOFF[min(attempt, len(RESTART_BACKOFF) - 1)])
                try:
                    await self._kill()
                    await self._spawn()
                    break
                except BridgeLinkError as e:
                    logger.warning("revo-bridge restart failed: %s", e)
            self.restarts += 1
            if self.on_restart is not None:
                try:
                    await self.on_restart()
                except Exception:
                    logger.exception("on_restart handler failed")

    # -------------------------------------------------------------------- reading

    async def _read_stdout(self, proc: asyncio.subprocess.Process) -> None:
        try:
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:
                    logger.error("revo-bridge sent a line over %d bytes; dropping the link", MAX_LINE_BYTES)
                    break
                if not line:
                    break
                await self._handle_line(line)
        finally:
            reason = "revo-bridge exited" if proc.returncode is not None else "revo-bridge stdout closed"
            if self._ready_future is not None and not self._ready_future.done():
                self._ready_future.set_exception(BridgeLinkError(f"{reason} before it was ready"))
            self._fail_pending(reason)
            if proc is self._proc:
                self.ready = None
                self._exited.set()

    async def _handle_line(self, raw: bytes) -> None:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return
        try:
            msg = json.loads(text)
        except json.JSONDecodeError:
            logger.warning("revo-bridge sent a non-JSON line: %.200s", text)
            return
        if not isinstance(msg, dict):
            logger.warning("revo-bridge sent a non-object line: %.200s", text)
            return

        if "event" in msg and "id" not in msg:
            if msg["event"] == "ready":
                if self._ready_future is not None and not self._ready_future.done():
                    self._ready_future.set_result(msg)
                return
            if self.on_event is not None:
                try:
                    await self.on_event(msg)
                except Exception:
                    logger.exception("on_event handler failed")
            return

        future = self._pending.pop(msg.get("id"), None)
        if future is None:
            # a reply to a request we already gave up on (timed out): drop it, so it
            # can never be mistaken for the answer to a later request
            logger.info("dropping reply to abandoned request id=%r", msg.get("id"))
            return
        if not future.done():
            future.set_result(msg)

    async def _read_stderr(self, proc: asyncio.subprocess.Process) -> None:
        while True:
            line = await proc.stderr.readline()
            if not line:
                return
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                logger.info("revo-bridge: %s", text)

    def _fail_pending(self, reason: str) -> None:
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(BridgeLinkError(reason))

    # ------------------------------------------------------------------- requests

    async def request(self, cmd: str, args: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict:
        """Send one command and return its `result`. Raises BridgeError for an error
        reply, BridgeLinkError if the bridge is unavailable or doesn't answer within
        `timeout` (in which case it is restarted)."""
        async with self._cmd_lock:
            return await self._request_unlocked(cmd, args or {}, timeout=timeout)

    async def _request_unlocked(self, cmd: str, args: dict, *, timeout: float | None = None) -> dict:
        proc = self._proc
        if proc is None or proc.returncode is not None or self.ready is None:
            raise BridgeLinkError("revo-bridge is not running (restarting?)")

        request_id = next(self._ids)
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        line = json.dumps({"id": request_id, "cmd": cmd, "args": args}, separators=(",", ":")) + "\n"
        try:
            proc.stdin.write(line.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as e:
            self._pending.pop(request_id, None)
            raise BridgeLinkError(f"revo-bridge stdin closed: {e}") from e

        limit = self.request_timeout if timeout is None else timeout
        try:
            reply = await asyncio.wait_for(future, limit)
        except asyncio.TimeoutError:
            self._pending.pop(request_id, None)
            logger.error("revo-bridge did not answer %s within %gs; restarting it", cmd, limit)
            await self._kill()  # the supervisor sees the exit and restarts it
            raise BridgeLinkError(f"revo-bridge did not answer {cmd!r} within {limit:g}s; it is being restarted") from None

        if reply.get("ok"):
            return reply.get("result") or {}
        raise BridgeError(cmd, reply.get("error") or {})


def bridge_argv(executable: str, extra_args: Sequence[str] = ()) -> list[str]:
    """The command line for the bridge: an executable (path, or a name on PATH) plus
    any extra arguments."""
    return [executable, *extra_args]


def bridge_env(extra_path_dirs: Sequence[str] = ()) -> dict[str, str] | None:
    """The bridge's environment: ours, with `extra_path_dirs` prepended to PATH (e.g.
    Qt's bin directory on Windows, which revo-bridge's DLLs need). None = inherit."""
    dirs = [d for d in extra_path_dirs if d]
    if not dirs:
        return None
    env = dict(os.environ)
    env["PATH"] = os.pathsep.join([*dirs, env.get("PATH", "")])
    return env
