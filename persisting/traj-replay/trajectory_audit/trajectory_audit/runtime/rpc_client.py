"""Synchronous, thread-safe client for Pi's strict JSONL RPC protocol.

The client deliberately keeps command responses and asynchronous agent events
separate.  A successful ``prompt`` response only acknowledges acceptance; a run
is complete only after a later ``agent_settled`` event.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import Any, Callable, Mapping, Sequence


JsonObject = dict[str, Any]


class PiRpcError(RuntimeError):
    """Base class for Pi RPC transport and command failures."""


class PiRpcProtocolError(PiRpcError):
    """Raised when stdout does not contain valid strict JSONL records."""


class PiRpcCommandError(PiRpcError):
    """Raised for a response with ``success: false``."""


class PiRpcTimeout(PiRpcError):
    """Raised when an RPC operation exceeds its hard deadline."""


class PiRpcRunInterrupted(PiRpcError):
    """Raised when the host requests interruption of an active agent run."""


class PiRpcProcessExited(PiRpcError):
    """Raised when the Pi subprocess exits before an operation completes."""


@dataclass(frozen=True, slots=True)
class SessionInfo:
    session_id: str
    session_file: str | None
    session_name: str | None
    model: JsonObject | None
    thinking_level: str
    is_streaming: bool
    is_compacting: bool
    message_count: int
    pending_message_count: int


@dataclass(frozen=True, slots=True)
class EntriesPage:
    entries: list[JsonObject]
    leaf_id: str | None
    cursor: str | None


@dataclass(slots=True)
class _PendingRequest:
    event: threading.Event
    response: JsonObject | None = None
    error: BaseException | None = None


class PiRpcClient:
    """Drive one persistent Pi RPC subprocess.

    One instance is intended to own at most one active agent run.  Pi events do
    not carry a request id, so serializing prompts is required for unambiguous
    ``agent_settled`` correlation.
    """

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        max_record_bytes: int = 64 * 1024 * 1024,
        event_history_limit: int = 20_000,
        stderr_limit_bytes: int = 2 * 1024 * 1024,
    ) -> None:
        if not argv:
            raise ValueError("argv must not be empty")
        if max_record_bytes < 1024:
            raise ValueError("max_record_bytes must be at least 1024")
        self.argv = tuple(str(item) for item in argv)
        self.cwd = str(Path(cwd).resolve()) if cwd is not None else None
        self.env = {**os.environ, **dict(env)} if env is not None else None
        self.max_record_bytes = int(max_record_bytes)
        self.stderr_limit_bytes = int(stderr_limit_bytes)
        self._process: subprocess.Popen[bytes] | None = None
        self._write_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._condition = threading.Condition()
        self._pending: dict[str, _PendingRequest] = {}
        self._next_request_id = 0
        self._event_sequence = 0
        # Event sequence of the most recently observed settled barrier.
        self._settled_sequence = 0
        self._events: deque[tuple[int, JsonObject]] = deque(maxlen=event_history_limit)
        self._listeners: list[Callable[[JsonObject], None]] = []
        self._stderr = bytearray()
        self._fatal_error: BaseException | None = None
        self._stopping = False
        self._threads: list[threading.Thread] = []

    @property
    def process(self) -> subprocess.Popen[bytes] | None:
        return self._process

    @property
    def settled_sequence(self) -> int:
        with self._condition:
            return self._settled_sequence

    @property
    def stderr_text(self) -> str:
        with self._condition:
            return bytes(self._stderr).decode("utf-8", errors="replace")

    def start(self, *, timeout: float = 30.0) -> SessionInfo:
        """Start Pi and use ``get_state`` as the readiness handshake."""
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if self._process is not None:
            raise RuntimeError("Pi RPC client is already started")
        self._process = subprocess.Popen(
            self.argv,
            cwd=self.cwd,
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._threads = [
            threading.Thread(target=self._read_stdout, name="pi-rpc-stdout", daemon=True),
            threading.Thread(target=self._read_stderr, name="pi-rpc-stderr", daemon=True),
            threading.Thread(target=self._watch_process, name="pi-rpc-wait", daemon=True),
        ]
        for thread in self._threads:
            thread.start()
        try:
            return self.get_session_info(timeout=timeout)
        except BaseException:
            self.terminate(grace_timeout=1.0, kill_timeout=1.0)
            raise

    def subscribe(self, listener: Callable[[JsonObject], None]) -> Callable[[], None]:
        with self._condition:
            self._listeners.append(listener)

        def unsubscribe() -> None:
            with self._condition:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return unsubscribe

    def send_command(self, command: Mapping[str, Any], *, timeout: float = 30.0) -> JsonObject:
        """Send one command and await its correlated response."""
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        process = self._require_process()
        with self._request_lock:
            self._next_request_id += 1
            request_id = f"req-{self._next_request_id}"
        pending = _PendingRequest(threading.Event())
        with self._condition:
            self._raise_if_failed_locked()
            self._pending[request_id] = pending
        payload = dict(command)
        payload["id"] = request_id
        record = (json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            with self._write_lock:
                stdin = process.stdin
                if stdin is None or stdin.closed:
                    raise PiRpcProcessExited("Pi RPC stdin is closed")
                stdin.write(record)
                stdin.flush()
        except BaseException as exc:
            with self._condition:
                self._pending.pop(request_id, None)
            if isinstance(exc, PiRpcError):
                raise
            raise PiRpcProcessExited(f"failed to write Pi RPC command: {exc}") from exc
        if not pending.event.wait(timeout):
            with self._condition:
                self._pending.pop(request_id, None)
            raise PiRpcTimeout(
                f"timed out after {timeout:.3f}s waiting for {payload.get('type')!r} response"
            )
        if pending.error is not None:
            raise pending.error
        response = pending.response
        if response is None:
            raise PiRpcProtocolError("request completed without a response")
        if response.get("success") is not True:
            raise PiRpcCommandError(str(response.get("error") or "Pi RPC command failed"))
        return response

    def prompt(self, message: str, *, timeout: float = 30.0) -> JsonObject:
        """Submit a prompt and wait only for its acceptance response."""
        return self.send_command({"type": "prompt", "message": message}, timeout=timeout)

    def prompt_and_wait(
        self,
        message: str,
        *,
        response_timeout: float = 30.0,
        settled_timeout: float = 3600.0,
        stop_requested: Callable[[], str | None] | None = None,
    ) -> list[JsonObject]:
        """Submit a prompt and wait for the corresponding settled barrier.

        The event baseline is captured before writing the prompt.  This avoids
        losing a very fast ``agent_settled`` event that arrives before the
        command-response waiter returns.
        """
        with self._run_lock:
            with self._condition:
                self._raise_if_failed_locked()
                reason = stop_requested() if stop_requested is not None else None
                if reason:
                    raise PiRpcRunInterrupted(reason)
                settled_baseline = self._settled_sequence
                event_baseline = self._event_sequence
            self.prompt(message, timeout=response_timeout)
            settled_event_sequence = self.wait_for_settled(
                after=settled_baseline,
                timeout=settled_timeout,
                stop_requested=stop_requested,
            )
            return self.events_between(event_baseline, settled_event_sequence)

    def wait_for_settled(
        self,
        *,
        after: int,
        timeout: float,
        stop_requested: Callable[[], str | None] | None = None,
    ) -> int:
        """Wait until an ``agent_settled`` event newer than ``after`` arrives."""
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                self._raise_if_failed_locked()
                reason = stop_requested() if stop_requested is not None else None
                if reason:
                    raise PiRpcRunInterrupted(reason)
                if self._settled_sequence > after:
                    return self._settled_sequence
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PiRpcTimeout(f"timed out after {timeout:.3f}s waiting for agent_settled")
                # Budget checks need a bounded polling interval because a listener
                # records usage immediately after the transport notification.
                self._condition.wait(min(remaining, 0.1 if stop_requested is not None else remaining))

    def events_between(self, after: int, through: int | None = None) -> list[JsonObject]:
        """Return retained events with sequence ``after < seq <= through``."""
        with self._condition:
            if self._events and after < self._events[0][0] - 1:
                raise PiRpcProtocolError("requested events have fallen out of the in-memory history")
            upper = self._event_sequence if through is None else through
            return [dict(event) for seq, event in self._events if after < seq <= upper]

    def get_session_info(self, *, timeout: float = 30.0) -> SessionInfo:
        response = self.send_command({"type": "get_state"}, timeout=timeout)
        data = self._response_data(response)
        model = data.get("model")
        return SessionInfo(
            session_id=str(data.get("sessionId") or ""),
            session_file=str(data["sessionFile"]) if data.get("sessionFile") else None,
            session_name=str(data["sessionName"]) if data.get("sessionName") else None,
            model=dict(model) if isinstance(model, dict) else None,
            thinking_level=str(data.get("thinkingLevel") or "off"),
            is_streaming=bool(data.get("isStreaming")),
            is_compacting=bool(data.get("isCompacting")),
            message_count=int(data.get("messageCount") or 0),
            pending_message_count=int(data.get("pendingMessageCount") or 0),
        )

    def get_entries(self, cursor: str | None = None, *, timeout: float = 30.0) -> EntriesPage:
        command: JsonObject = {"type": "get_entries"}
        if cursor is not None:
            command["since"] = cursor
        data = self._response_data(self.send_command(command, timeout=timeout))
        raw_entries = data.get("entries")
        if not isinstance(raw_entries, list) or not all(isinstance(item, dict) for item in raw_entries):
            raise PiRpcProtocolError("get_entries response has invalid entries")
        entries = [dict(item) for item in raw_entries]
        next_cursor = str(entries[-1]["id"]) if entries and entries[-1].get("id") else cursor
        leaf_id = str(data["leafId"]) if data.get("leafId") is not None else None
        return EntriesPage(entries=entries, leaf_id=leaf_id, cursor=next_cursor)

    def abort(self, *, timeout: float = 15.0) -> None:
        """Abort the current run; hard-stop the process if Pi does not respond."""
        try:
            self.send_command({"type": "abort"}, timeout=timeout)
        except BaseException:
            self.terminate(grace_timeout=1.0, kill_timeout=1.0)
            raise

    def terminate(self, *, grace_timeout: float = 5.0, kill_timeout: float = 2.0) -> None:
        """Close stdin, then escalate from SIGTERM to SIGKILL on hard deadlines."""
        process = self._process
        if process is None:
            return
        self._stopping = True
        self._fail(PiRpcProcessExited("Pi RPC process was terminated by its host"))
        if process.poll() is None:
            try:
                if process.stdin is not None and not process.stdin.closed:
                    process.stdin.close()
            except OSError:
                pass
            if not self._wait_process_exit(process, grace_timeout):
                process.terminate()
                if not self._wait_process_exit(process, kill_timeout):
                    process.kill()
                    self._wait_process_exit(process, kill_timeout)
        for stream in (process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=0.2)
        self._process = None

    def __enter__(self) -> "PiRpcClient":
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        del exc_type, exc, traceback
        self.terminate()

    def _read_stdout(self) -> None:
        process = self._process
        stream = process.stdout if process is not None else None
        if stream is None:
            return
        buffer = bytearray()
        try:
            while True:
                chunk = stream.read(64 * 1024)
                if not chunk:
                    break
                buffer.extend(chunk)
                while True:
                    newline = buffer.find(b"\n")
                    if newline < 0:
                        break
                    line = bytes(buffer[:newline])
                    del buffer[: newline + 1]
                    self._decode_record(line)
                if len(buffer) > self.max_record_bytes:
                    raise PiRpcProtocolError(
                        f"Pi RPC record exceeds {self.max_record_bytes} bytes without LF delimiter"
                    )
            if buffer:
                self._decode_record(bytes(buffer))
        except BaseException as exc:
            self._fail(exc if isinstance(exc, PiRpcError) else PiRpcProtocolError(str(exc)))

    def _decode_record(self, raw_line: bytes) -> None:
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        if not raw_line:
            raise PiRpcProtocolError("empty record on Pi RPC stdout")
        if len(raw_line) > self.max_record_bytes:
            raise PiRpcProtocolError(f"Pi RPC record exceeds {self.max_record_bytes} bytes")
        try:
            decoded = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PiRpcProtocolError(f"invalid JSON record on Pi RPC stdout: {exc}") from exc
        if not isinstance(decoded, dict):
            raise PiRpcProtocolError("Pi RPC record must be a JSON object")
        self._dispatch(decoded)

    def _dispatch(self, record: JsonObject) -> None:
        listeners: list[Callable[[JsonObject], None]] = []
        with self._condition:
            if record.get("type") == "response" and isinstance(record.get("id"), str):
                pending = self._pending.pop(str(record["id"]), None)
                if pending is not None:
                    pending.response = record
                    pending.event.set()
                return
            self._event_sequence += 1
            sequence = self._event_sequence
            self._events.append((sequence, record))
            if record.get("type") == "agent_settled":
                self._settled_sequence = sequence
            listeners = list(self._listeners)
            self._condition.notify_all()
        for listener in listeners:
            try:
                listener(dict(record))
            except Exception:
                # A UI/logging callback must never kill the transport reader.
                continue

    def _read_stderr(self) -> None:
        process = self._process
        stream = process.stderr if process is not None else None
        if stream is None:
            return
        try:
            while True:
                chunk = stream.read(64 * 1024)
                if not chunk:
                    return
                with self._condition:
                    self._stderr.extend(chunk)
                    overflow = len(self._stderr) - self.stderr_limit_bytes
                    if overflow > 0:
                        del self._stderr[:overflow]
        except (OSError, ValueError):
            return

    def _watch_process(self) -> None:
        process = self._process
        if process is None:
            return
        return_code = process.wait()
        if not self._stopping:
            self._fail(PiRpcProcessExited(f"Pi RPC process exited with code {return_code}"))

    def _fail(self, error: BaseException) -> None:
        with self._condition:
            if self._fatal_error is None:
                self._fatal_error = error
            pending = list(self._pending.values())
            self._pending.clear()
            for item in pending:
                item.error = self._fatal_error
                item.event.set()
            self._condition.notify_all()

    def _raise_if_failed_locked(self) -> None:
        if self._fatal_error is not None:
            raise self._fatal_error
        process = self._process
        if process is not None and process.poll() is not None and not self._stopping:
            raise PiRpcProcessExited(f"Pi RPC process exited with code {process.returncode}")

    def _require_process(self) -> subprocess.Popen[bytes]:
        process = self._process
        if process is None:
            raise RuntimeError("Pi RPC client has not been started")
        return process

    @staticmethod
    def _response_data(response: JsonObject) -> JsonObject:
        data = response.get("data")
        if not isinstance(data, dict):
            raise PiRpcProtocolError("Pi RPC response is missing object data")
        return data

    @staticmethod
    def _wait_process_exit(process: subprocess.Popen[bytes], timeout: float) -> bool:
        try:
            process.wait(timeout=max(0.0, timeout))
            return True
        except subprocess.TimeoutExpired:
            return False


__all__ = [
    "EntriesPage",
    "PiRpcClient",
    "PiRpcCommandError",
    "PiRpcError",
    "PiRpcProcessExited",
    "PiRpcProtocolError",
    "PiRpcRunInterrupted",
    "PiRpcTimeout",
    "SessionInfo",
]
