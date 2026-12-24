"""A language server that misbehaves on request: ``python fake_lsp.py SPEC.json``.

Without ``upstream`` it answers from the spec alone. With ``upstream`` (a real server's command)
it passes every message through and changes the ones the spec names, so a test gets a real answer
with one fault in it. Keys of the spec, all optional:

- ``upstream``: the command of the server to stand in front of.
- ``upstream_pidfile``: where to write that server's process id.
- ``version``: the ``serverInfo.version`` of the ``initialize`` result.
- ``drop_capability``: a capability removed from the ``initialize`` result.
- ``encoding``: the ``positionEncoding`` of the ``initialize`` result.
- ``actions``: method -> what to do with a request of it:
  ``"hang"`` (never answer), ``"stall"`` (stop reading the input), ``"die"`` (exit without answering), ``"garbage"``
  (bytes that are not LSP), ``"error"`` (an error reply), ``"unknown_id"`` (a reply to a request never sent),
  ``"flood_stderr"`` (1 MB on standard error, then the answer), ``{"drop": {"suffix": path, "line": n}}`` (the result
  without the locations in that file on that 0-based line), ``{"append": item}`` (the result with one more item),
  ``{"result": value}``, and ``{"expect": position, "result": value}`` (the value when the request's position is that
  one, an error otherwise). For the ``exit`` notification, ``"ignore"`` (keep running).
- ``split``: every reply is written in three pieces.
- ``hold``: replies wait until no request has arrived for 50 ms; the result of a ``stats``
  request then has the most requests that were unanswered at once.
- ``ask_client``: before answering ``initialize``, send the client a request; ``stats`` says
  whether it was answered.
- ``ignore_eof``: keep running when the input closes.
- ``ignore_sigterm``: keep running when sent SIGTERM.
- ``own_session``: leave the process group the client started it in (``setsid``).
- ``pidfile``: where to write this process's id.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO, Any

CAPABILITIES = {
    "referencesProvider": True,
    "callHierarchyProvider": True,
    "definitionProvider": True,
    "positionEncoding": "utf-32",
}


def read_message(stream: IO[bytes]) -> dict[str, Any] | None:
    length = None
    while True:
        line = stream.readline()
        if not line:
            return None
        if line == b"\r\n":
            break
        name, _, value = line.partition(b":")
        if name.lower() == b"content-length":
            length = int(value)
    assert length is not None
    return json.loads(stream.read(length))


class Fake:
    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.actions: dict[str, Any] = spec.get("actions", {})
        self.out = sys.stdout.buffer
        self.lock = threading.Lock()
        self.methods: dict[Any, str] = {}
        self.held: list[dict[str, Any]] = []
        self.last_request = 0.0
        self.max_outstanding = 0
        self.client_answered = False
        self.upstream: subprocess.Popen[bytes] | None = None
        if spec.get("upstream"):
            self.upstream = subprocess.Popen(spec["upstream"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            if "upstream_pidfile" in spec:
                write_pid(spec["upstream_pidfile"], self.upstream.pid)

    def write(self, message: dict[str, Any]) -> None:
        body = json.dumps({"jsonrpc": "2.0", **message}).encode()
        frame = b"Content-Length: %d\r\n\r\n%b" % (len(body), body)
        with self.lock:
            if self.spec.get("split"):
                for piece in (frame[:7], frame[7 : len(frame) // 2], frame[len(frame) // 2 :]):
                    self.out.write(piece)
                    self.out.flush()
                    time.sleep(0.002)
            else:
                self.out.write(frame)
                self.out.flush()

    def changed(self, method: str, result: Any) -> dict[str, Any]:
        """The reply fields for ``result`` of a ``method`` request, after the spec's change."""
        action = self.actions.get(method)
        if method == "initialize" and isinstance(result, dict):
            if "version" in self.spec:
                result["serverInfo"] = {"name": "fake", "version": self.spec["version"]}
            if "encoding" in self.spec:
                result["capabilities"]["positionEncoding"] = self.spec["encoding"]
            result["capabilities"].pop(self.spec.get("drop_capability"), None)
        if action == "error":
            return {"error": {"code": -32603, "message": "the fake fails this request"}}
        if isinstance(action, dict) and "drop" in action:
            suffix, line = action["drop"]["suffix"], action["drop"]["line"]
            kept = [x for x in result if not (x["uri"].endswith(suffix) and x["range"]["start"]["line"] == line)]
            return {"result": kept}
        if isinstance(action, dict) and "append" in action:
            return {"result": [*result, action["append"]]}
        return {"result": result}

    def scripted(self, message: dict[str, Any]) -> None:
        method, action = message["method"], self.actions.get(message["method"])
        if method == "initialize":
            if self.spec.get("ask_client"):
                self.write({"id": "ask-1", "method": "workspace/configuration", "params": {"items": [{}, {}]}})
            result: Any = {
                "serverInfo": {"name": "fake", "version": "0 (fake)"},
                "capabilities": dict(CAPABILITIES),
            }
        elif method == "stats":
            result = {"max_outstanding": self.max_outstanding, "client_answered": self.client_answered}
        elif isinstance(action, dict) and "result" in action:
            result = action["result"]
            if "expect" in action and message["params"].get("position") != action["expect"]:
                self.write({"id": message["id"], "error": {"code": -32602, "message": "another position"}})
                return
        else:
            result = None
        self.write({"id": message["id"], **self.changed(method, result)})

    def release_held(self) -> None:
        while True:
            time.sleep(0.01)
            with self.lock:
                quiet = self.held and time.monotonic() - self.last_request > 0.05
                ready, self.held = (
                    (self.held, list[dict[str, object]]()) if quiet else (list[dict[str, object]](), self.held)
                )
            for message in ready:
                self.scripted(message)

    def relay_upstream(self) -> None:
        assert self.upstream is not None
        assert self.upstream.stdout is not None
        while (message := read_message(self.upstream.stdout)) is not None:
            if "id" in message and "method" not in message and "result" in message:
                method = self.methods.pop(message["id"], "")
                message = {"id": message["id"], **self.changed(method, message["result"])}
            self.write(message)
        os._exit(0)

    def request(self, message: dict[str, Any]) -> None:
        method = message["method"]
        action = self.actions.get(method)
        if action == "hang":
            return
        if action == "stall":
            time.sleep(3600)
        if action == "die":
            self.stop(1)
        if action == "garbage":
            self.out.write(b"HTTP/1.1 500 Internal Server Error\r\n\r\n<html>not LSP</html>" * 100)
            self.out.flush()
            return
        if action == "unknown_id":
            self.write({"id": 987654, "result": None})
            return
        if action == "flood_stderr":
            sys.stderr.buffer.write(b"x" * (1 << 20))
            sys.stderr.buffer.flush()
        if self.upstream is not None:
            self.methods[message["id"]] = method
            self.forward(message)
        elif self.spec.get("hold") and method not in ("initialize", "shutdown", "stats"):
            with self.lock:
                self.held.append(message)
                self.last_request = time.monotonic()
                self.max_outstanding = max(self.max_outstanding, len(self.held))
        else:
            self.scripted(message)

    def forward(self, message: dict[str, Any]) -> None:
        assert self.upstream is not None
        assert self.upstream.stdin is not None
        body = json.dumps(message).encode()
        self.upstream.stdin.write(b"Content-Length: %d\r\n\r\n%b" % (len(body), body))
        self.upstream.stdin.flush()

    def stop(self, code: int) -> None:
        if self.upstream is not None:
            self.upstream.kill()
        os._exit(code)

    def serve(self) -> None:
        if self.upstream is not None:
            threading.Thread(target=self.relay_upstream, daemon=True).start()
        if self.spec.get("hold"):
            threading.Thread(target=self.release_held, daemon=True).start()
        while (message := read_message(sys.stdin.buffer)) is not None:
            if "method" not in message:
                self.client_answered = message.get("id") == "ask-1" and message.get("result") == [None, None]
            elif "id" in message:
                self.request(message)
            elif message["method"] == "exit":
                if self.actions.get("exit") != "ignore":
                    self.stop(0)
            elif self.upstream is not None:
                self.forward(message)
        while self.spec.get("ignore_eof"):
            time.sleep(60)
        self.stop(0)


def write_pid(path: str, pid: int) -> None:
    # Tests poll for the file to exist; the rename makes it appear with its content.
    with Path(f"{path}.tmp").open("w", encoding="utf-8") as pid_file:
        pid_file.write(str(pid))
    Path(f"{path}.tmp").replace(path)


if __name__ == "__main__":
    with Path(sys.argv[1]).open(encoding="utf-8") as spec_file:
        loaded = json.load(spec_file)
    if "pidfile" in loaded:
        write_pid(loaded["pidfile"], os.getpid())
    if loaded.get("own_session"):
        os.setsid()
    if loaded.get("ignore_sigterm"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Fake(loaded).serve()
