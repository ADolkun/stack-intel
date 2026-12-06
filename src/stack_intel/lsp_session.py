"""A synchronous LSP 3.17 client over stdio, for one server process that lives for one call.

``LspSession`` starts the server, speaks to it until one deadline, and ends it:

- One thread and no blocking call: the server's two output pipes and its input pipe are read and
  written as they become ready, so a server that stops reading, floods its standard error or sends
  nothing cannot hold the caller past the deadline.
- At most ``MAX_IN_FLIGHT`` requests are unanswered at a time; the rest wait their turn.
- The server runs in a process group of its own, led by a guard process that holds a pipe from
  this one. ``close`` ends the group (SIGTERM, then SIGKILL) and reaps it. When this process dies
  without closing, SIGKILL included, the pipe closes and the guard kills the group, so a server
  that is stuck and would not notice its own input closing is not left running.
- An error reply is an ``LspReplyError``, never an empty result; anything that is not LSP ends the
  session with ``LspDied``.
"""

from __future__ import annotations

import json
import os
import selectors
import subprocess
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from stack_intel.process_group import end_group

MAX_IN_FLIGHT = 500
# A reply of every reference of a common name is a few MB; nothing a server sends is near this.
MAX_FRAME_BYTES = 256 << 20
SHUTDOWN_S = 1.0
GRACE_S = 0.2
# A killed process is reaped at once; the bound is for a kernel that does not deliver the signal.
REAP_S = 5.0
POSITION_ENCODINGS = ("utf-32", "utf-16")

_HEADER_END = b"\r\n\r\n"
_MAX_HEADER_BYTES = 4096
_STDERR_KEPT = 2000
# Reads until its input closes, which is when the process holding the other end is gone.
_GUARD = ("/bin/sh", "-c", "read _; kill -KILL 0")


class LspError(Exception):
    """The session cannot answer."""


class LspTimeout(LspError):
    """The deadline passed."""


class LspDied(LspError):
    """The server exited, closed its output, or sent what is not LSP."""


class LspReplyError(LspError):
    """The server answered one request with an error."""

    def __init__(self, method: str, code: object, message: object) -> None:
        super().__init__(f"{method}: {code} {message}")
        self.method = method
        self.code = code
        self.message = str(message)


class LspSession:
    """One server process. Use as a context manager, or call ``close``.

    ``deadline_s`` covers everything from the start of the process to the last reply; past it every
    call raises ``LspTimeout``. ``requests`` counts the requests sent, ``initialize`` and ``shutdown``
    included. ``pid`` is the server and ``group`` its process group, which is the guard's process id.
    """

    def __init__(
        self,
        command: Sequence[str],
        cwd: Path,
        *,
        deadline_s: float,
        env: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._deadline = clock() + deadline_s
        self.encoding = ""
        self.requests = 0
        self._next_id = 0
        self._queued: deque[tuple[int, bytes]] = deque()
        self._waiting: set[int] = set()
        self._replies: dict[int, Mapping[str, Any]] = {}
        self._inbox = bytearray()
        self._outbox = bytearray()
        self._stderr = bytearray()
        self._failed = False
        self._closed = False
        # Before any process, so that running out of descriptors here leaves nothing to end.
        self._selector = selectors.DefaultSelector()
        try:
            self._guard = subprocess.Popen(
                _GUARD, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, process_group=0
            )
        except BaseException:
            self._selector.close()
            raise
        try:
            self._proc = subprocess.Popen(
                list(command),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                env=None if env is None else dict(env),
                bufsize=0,
                process_group=self._guard.pid,
            )
        except BaseException:
            self._selector.close()
            self._end_group(0.0)
            raise
        self.pid = self._proc.pid
        self.group = self._guard.pid
        try:
            assert self._proc.stdin and self._proc.stdout and self._proc.stderr
            self._stdin = self._proc.stdin.fileno()
            self._stdout = self._proc.stdout.fileno()
            for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                os.set_blocking(stream.fileno(), False)
            self._selector.register(self._stdout, selectors.EVENT_READ)
            self._selector.register(self._proc.stderr.fileno(), selectors.EVENT_READ)
        except BaseException:
            self._closed = True
            self._release(exited=False)
            raise

    def __enter__(self) -> LspSession:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def stderr_tail(self) -> str:
        return self._stderr.decode("utf-8", "replace").strip()

    # Requests ---------------------------------------------------------------

    def initialize(self, root: Path, capabilities: Mapping[str, Any]) -> Mapping[str, Any]:
        """The ``initialize`` result. Sets ``encoding`` to the negotiated position encoding, which LSP
        defines as ``utf-16`` when the server names none."""
        uri = root.as_uri()
        result = self.request(
            "initialize",
            {
                "processId": os.getpid(),
                "rootUri": uri,
                "workspaceFolders": [{"uri": uri, "name": root.name}],
                "capabilities": {**capabilities, "general": {"positionEncodings": list(POSITION_ENCODINGS)}},
            },
        )
        if not isinstance(result, Mapping):
            raise LspDied(f"initialize answered {type(result).__name__}, not an object")
        server = result.get("capabilities")
        self.encoding = str(server.get("positionEncoding", "utf-16")) if isinstance(server, Mapping) else ""
        self.notify("initialized", {})
        return result

    def request(self, method: str, params: object) -> Any:
        """The result of one request. Raises ``LspReplyError`` for an error reply."""
        reply = self.request_many(method, [params])[0]
        if isinstance(reply, LspReplyError):
            raise reply
        return reply

    def request_many(self, method: str, params: Sequence[object]) -> list[Any]:
        """One result per item of ``params``, in order; an ``LspReplyError`` where the server answered
        with an error."""
        ids = []
        for item in params:
            self._next_id += 1
            ids.append(self._next_id)
            self._queued.append((self._next_id, _frame({"id": self._next_id, "method": method, "params": item})))
        wanted = set(ids)
        self._pump(lambda: wanted <= self._replies.keys())
        out: list[Any] = []
        for request_id in ids:
            reply = self._replies.pop(request_id)
            error = reply.get("error")
            if error is not None:
                code, message = (
                    (error.get("code"), error.get("message")) if isinstance(error, Mapping) else (None, error)
                )
                out.append(LspReplyError(method, code, message))
            else:
                out.append(reply.get("result"))
        return out

    def notify(self, method: str, params: object) -> None:
        self._outbox += _frame({"method": method, "params": params})

    # The loop ----------------------------------------------------------------

    def _pump(self, done: Callable[[], bool]) -> None:
        if self._failed or self._closed:
            raise LspDied("the session has ended")
        try:
            while not done():
                self._send_queued()
                remaining = self._deadline - self._clock()
                if remaining <= 0:
                    raise LspTimeout
                self._set_writing(bool(self._outbox))
                ready = self._selector.select(remaining)
                if not ready:
                    raise LspTimeout
                for key, events in ready:
                    if events & selectors.EVENT_WRITE:
                        self._write()
                    elif key.fd == self._stdout:
                        self._read_replies()
                    else:
                        self._read_stderr(key.fd)
        except BaseException:
            self._failed = True
            raise

    def _send_queued(self) -> None:
        while self._queued and len(self._waiting) < MAX_IN_FLIGHT:
            request_id, frame = self._queued.popleft()
            self._waiting.add(request_id)
            self._outbox += frame
            self.requests += 1

    def _set_writing(self, wanted: bool) -> None:
        registered = self._stdin in self._selector.get_map()
        if wanted and not registered:
            self._selector.register(self._stdin, selectors.EVENT_WRITE)
        elif registered and not wanted:
            self._selector.unregister(self._stdin)

    def _write(self) -> None:
        try:
            sent = os.write(self._stdin, self._outbox[:65536])
        except BlockingIOError:
            return
        except OSError as exc:
            raise LspDied(f"the server closed its input: {exc}") from exc
        del self._outbox[:sent]

    def _read_stderr(self, fd: int) -> None:
        try:
            chunk = os.read(fd, 65536)
        except BlockingIOError:
            return
        if not chunk:
            self._selector.unregister(fd)
            return
        self._stderr += chunk
        del self._stderr[:-_STDERR_KEPT]

    def _read_replies(self) -> None:
        try:
            chunk = os.read(self._stdout, 1 << 20)
        except BlockingIOError:
            return
        if not chunk:
            raise LspDied("the server closed its output")
        self._inbox += chunk
        while (message := self._next_message()) is not None:
            self._dispatch(message)

    def _next_message(self) -> Mapping[str, Any] | None:
        end = self._inbox.find(_HEADER_END)
        if end < 0:
            if len(self._inbox) > _MAX_HEADER_BYTES:
                raise LspDied("the server sent a header that does not end")
            return None
        length = None
        for line in bytes(self._inbox[:end]).split(b"\r\n"):
            name, _, value = line.partition(b":")
            if name.strip().lower() == b"content-length" and value.strip().isdigit():
                length = int(value)
        if length is None or length > MAX_FRAME_BYTES:
            raise LspDied(f"the server sent a header without a usable Content-Length: {bytes(self._inbox[:80])!r}")
        start = end + len(_HEADER_END)
        if len(self._inbox) < start + length:
            return None
        body = bytes(self._inbox[start : start + length])
        del self._inbox[: start + length]
        try:
            message = json.loads(body)
        except ValueError as exc:
            raise LspDied(f"the server sent a message that is not JSON: {body[:80]!r}") from exc
        if not isinstance(message, dict):
            raise LspDied(f"the server sent a message that is not an object: {body[:80]!r}")
        return message

    def _dispatch(self, message: Mapping[str, Any]) -> None:
        request_id = message.get("id")
        if "method" in message:
            if request_id is not None:
                # A request to the client. Nothing here is configurable, so each configuration item is null.
                params = message.get("params")
                items = params.get("items") if isinstance(params, Mapping) else None
                result = [None] * len(items) if isinstance(items, list) else None
                self._outbox += _frame({"id": request_id, "result": result})
            return
        if request_id not in self._waiting:
            raise LspDied(f"the server answered a request that was not sent: id {request_id!r}")
        self._waiting.discard(request_id)
        self._replies[request_id] = message

    # The end -----------------------------------------------------------------

    def close(self) -> None:
        """Shut the server down, or end it when it failed or does not leave within ``SHUTDOWN_S`` or
        the deadline, whichever is sooner. Whatever is raised on the way, no process of the session
        is left, and none unreaped."""
        if self._closed:
            return
        exited = False
        try:
            exited = self._shut_down()
        finally:
            self._closed = True
            self._release(exited)

    def _shut_down(self) -> bool:
        """Whether the server left on being asked."""
        if self._failed or self._proc.poll() is not None:
            return self._proc.poll() is not None
        self._deadline = min(self._deadline, self._clock() + SHUTDOWN_S)
        try:
            self.request("shutdown", None)
            self.notify("exit", None)
            self._pump(lambda: not self._outbox)
            self._proc.wait(max(self._deadline - self._clock(), 0.0))
        except LspError, subprocess.TimeoutExpired:
            return False
        return True

    def _release(self, exited: bool) -> None:
        try:
            self._selector.close()
            for stream in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        finally:
            try:
                # Past the deadline nothing waits for a server that holds no state worth an orderly end.
                self._end_group(0.0 if exited or self._clock() >= self._deadline else GRACE_S)
            finally:
                # A server that left the group (`setsid`) is still this process's child under this id.
                try:
                    self._proc.kill()
                except OSError:
                    pass
                _reap(self._proc)

    def _end_group(self, grace_s: float) -> None:
        # The guard leads the group and is reaped last, so the group id is this session's until then.
        try:
            end_group(self._guard.pid, grace_s)
        finally:
            if self._guard.stdin is not None:
                self._guard.stdin.close()
            _reap(self._guard)


def _reap(process: subprocess.Popen[bytes]) -> None:
    try:
        process.wait(REAP_S)
    except subprocess.TimeoutExpired:
        pass


def _frame(message: dict[str, Any]) -> bytes:
    body = json.dumps({"jsonrpc": "2.0", **message}, separators=(",", ":")).encode()
    return b"Content-Length: %d\r\n\r\n%b" % (len(body), body)


def wire_column(text: str, column: int, encoding: str) -> int:
    """The LSP ``character`` of the 0-based code point ``column`` on the line ``text``."""
    if encoding == "utf-32":
        return column
    return len(text[:column].encode("utf-16-le", "surrogatepass")) // 2


def code_point_column(text: str, character: int, encoding: str) -> int:
    """The 0-based code point column of the LSP ``character`` on the line ``text``."""
    if encoding == "utf-32":
        return character
    return len(text.encode("utf-16-le", "surrogatepass")[: character * 2].decode("utf-16-le", "replace"))
