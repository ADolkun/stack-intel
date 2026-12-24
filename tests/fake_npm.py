"""A stand-in for ``subprocess.run`` that answers the runtime probe as Node.js or
Bun, and ``npm ci`` or ``bun install`` with what the real installer would write.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Unpack

from spawn_options import RunOptions

# A directory no machine has, so no real npm is ever beside the fake node: the installer
# prefers the npm beside the runtime, and CI images ship one in /usr/local/bin.
FAKE_BIN = "/nonexistent/stack-intel-test/fake-bin"
NODE = f"{FAKE_BIN}/node"
NPM = f"{FAKE_BIN}/npm"
BUN = f"{FAKE_BIN}/bun"
NPM_VERSION = "11.6.2"
BUN_VERSION = "1.4.5"
PLATFORM = ("linux", "x64")
PLATFORM_PACKAGE = "@typescript/typescript-linux-x64"


def which(name: str) -> str | None:
    """A PATH with Node.js and npm."""
    return {"node": NODE, "npm": NPM}.get(name)


def which_bun(name: str) -> str | None:
    """A PATH with Bun only."""
    return {"bun": BUN}.get(name)


# The binary a fake probe reports by default: no machine has it, so the path that was found runs,
# whether or not the machine has a node or a bun at NODE or BUN.
ABSENT_BINARY = "/nonexistent/stack-intel-test/bin/runtime"


def node_probe(version: str = "24.21.0", binary: str = ABSENT_BINARY) -> bytes:
    return json.dumps([version, None, binary, *PLATFORM]).encode() + b"\n"


def bun_probe(version: str = BUN_VERSION, binary: str = ABSENT_BINARY) -> bytes:
    """Bun reports the Node.js version it is compatible with next to its own."""
    return json.dumps(["26.3.0", version, binary, *PLATFORM]).encode() + b"\n"


def _package(directory: Path, name: str, version: str) -> None:
    directory.mkdir(parents=True)
    (directory / "package.json").write_text(json.dumps({"name": name, "version": version}))


class FakeInstaller:
    """Answers three commands: the runtime probe (``probe_out``; the directory
    it runs in is recorded in ``probed_in``, and with ``works_in`` it answers
    only there, as a version manager's shim with no global version), ``--version``
    of npm or bun, and the install, which is recorded in ``calls``.

    ``npm ci`` writes a TypeScript package under ``node_modules``, or, with
    ``typescript``, a link to an existing one. ``bun install`` also writes the
    platform package and fills its cache directory; ``bun_layout`` changes what
    it leaves, once the packages are there.
    """

    def __init__(
        self,
        *,
        exit_code: int = 0,
        version: str = "7.1.2",
        probe_out: bytes | None = None,
        typescript: Path | None = None,
        runtime: str = NODE,
        works_in: Path | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.exit_code = exit_code
        self.version = version
        self.probe_out = probe_out if probe_out is not None else node_probe()
        self.probed_in: list[Path] = []
        self.works_in = works_in
        self.typescript = typescript
        self.runtime = runtime
        self.before_exit: Callable[[Path], object] = lambda cwd: None
        self.bun_layout: Callable[[Path], object] = lambda cwd: None

    def __call__(self, cmd: list[str], **kwargs: Unpack[RunOptions]) -> SimpleNamespace:
        if cmd[0] == self.runtime and cmd[1] == "--print":
            self.probed_in.append(Path(kwargs["cwd"]))
            if self.works_in is not None and Path(kwargs["cwd"]) != self.works_in:
                return SimpleNamespace(returncode=1, stdout=b"", stderr=b"shim: no version is set here\n")
            return SimpleNamespace(returncode=0, stdout=self.probe_out, stderr=b"")
        bun = cmd[1] == "install" or (cmd[1] == "--version" and Path(cmd[0]).name != "npm")
        if cmd[1] == "--version":
            printed = BUN_VERSION if bun else NPM_VERSION
            return SimpleNamespace(returncode=0, stdout=f"{printed}\n".encode(), stderr=b"")
        cwd = Path(kwargs["cwd"])
        self.calls.append(
            {"cmd": cmd, "cwd": cwd, "env": kwargs.get("env"), "files": sorted(p.name for p in cwd.iterdir())}
        )
        self.before_exit(cwd)
        if self.exit_code:
            return SimpleNamespace(
                returncode=self.exit_code, stdout=b"", stderr=b"npm error 404\nnpm error not found\n"
            )
        package = cwd / "node_modules" / "typescript"
        if self.typescript is not None:
            package.parent.mkdir(parents=True)
            package.symlink_to(self.typescript)
        else:
            _package(package, "typescript", self.version)
        if bun:
            _package(cwd / "node_modules" / PLATFORM_PACKAGE, PLATFORM_PACKAGE, self.version)
            assert kwargs["env"] is not None
            (Path(kwargs["env"]["BUN_INSTALL_CACHE_DIR"]) / "typescript.tgz").write_bytes(b"cached")
            self.bun_layout(cwd)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
