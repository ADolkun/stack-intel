import os, subprocess, sys, tempfile, time
from pathlib import Path

sys.path[:0] = ["tests"]
import test_launch_lines as t
from stack_intel.launcher import Launcher

BROKEN = "# Guide\n\nSee [the missing page](missing.md).\n"


def timed(label, f):
    s = time.monotonic()
    out = f()
    print(f"  {label}: {time.monotonic() - s:.2f}s rc={out.returncode} printed={bool(out.stdout)} err={out.stderr[-300:]!r}", flush=True)
    return out


def pycs(path):
    return sum(1 for _ in Path(path).rglob("*.pyc")) if path and Path(path).exists() else -1


def scenario(name, root):
    print(f"== {name}", flush=True)
    uv = t._uv(root)
    uv.env["STACK_INTEL_HOOK_DEBUG"] = "1"
    py = os.environ.get("UV_PYTHON_INSTALL_DIR", "")
    print(f"  python pycs before: {pycs(py)}", flush=True)
    timed("SessionStart s1", lambda: uv.hook("SessionStart", "s1"))
    m = Path(uv.env["STACK_INTEL_CACHE_DIR"]) / "latest-3.14"
    s = time.monotonic()
    while not uv.cached():
        time.sleep(1)
    print(f"  cached after {time.monotonic() - s:.1f}s, record={m.exists() and m.read_text()!r}", flush=True)
    while not m.exists():
        time.sleep(0.2)
    print(f"  record after {time.monotonic() - s:.1f}s", flush=True)
    for i in range(2, 6):
        inode = m.stat().st_ino
        timed(f"SessionStart s{i}", lambda: uv.hook("SessionStart", f"s{i}"))
        start = any((Path(uv.env["STACK_INTEL_CACHE_DIR"]) / "hooks" / f"s{i}").glob("start-*.json"))
        print(f"  start recorded: {start}", flush=True)
        (uv.repo / t.DOC).write_text(BROKEN)
        timed(f"PostToolUse s{i}", lambda: uv.hook("PostToolUse", f"s{i}", t.DOC))
        (uv.repo / t.DOC).write_text(t.GUIDE)
        s = time.monotonic()
        t._settled(m, inode)
        print(f"  refresh settled {time.monotonic() - s:.1f}s later", flush=True)
    for k in range(2):
        timed(f"offline --version #{k}", lambda: uv.sh(f"{uv.at.offline} --version"))
    for k in range(2):
        timed(f"/usr/bin/git --version #{k}", lambda: uv.sh("git --version"))
    pre = tempfile.mkdtemp()
    for k in range(2):
        sid = f"pyc{k}"
        timed(f"SessionStart no-pyc {k}", lambda: uv.sh(next(h for h in t.wiring_json.HOOKS if h.event == "SessionStart").command(uv.at), {"session_id": sid, "cwd": str(uv.repo), "hook_event_name": "SessionStart"}, PYTHONPYCACHEPREFIX=tempfile.mkdtemp()))
    print(f"  python pycs after: {pycs(py)}", flush=True)


base = Path(tempfile.mkdtemp())
scenario("A: Python and environment new", base / "a")
scenario("B: Python warm, environment new", base / "b")
