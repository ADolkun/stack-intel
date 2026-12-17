import os, subprocess, sys, tempfile, time
from pathlib import Path

sys.path[:0] = ["tests"]
import test_launch_lines as t

BROKEN = "# Guide\n\nSee [the missing page](missing.md).\n"


def timed(label, f):
    s = time.monotonic()
    out = f()
    print(f"  {label}: {time.monotonic() - s:.2f}s printed={bool(out.stdout)}", flush=True)
    return out


def scenario(name, settle, compile_env):
    root = Path(tempfile.mkdtemp())
    os.environ["UV_PYTHON_INSTALL_DIR"] = str(root / "py")
    print(f"== {name} (load {os.getloadavg()[0]:.0f})", flush=True)
    uv = t._uv(root)
    if compile_env:
        uv.env["UV_COMPILE_BYTECODE"] = "1"
    uv.hook("SessionStart", "s1")
    m = Path(uv.env["STACK_INTEL_CACHE_DIR"]) / "latest-3.14"
    while not (uv.cached() and m.exists()):
        time.sleep(0.2)
    uv.env.pop("UV_COMPILE_BYTECODE", None)
    for i in range(2, 5):
        inode = m.stat().st_ino
        timed(f"SessionStart s{i}", lambda: uv.hook("SessionStart", f"s{i}"))
        start = any((Path(uv.env["STACK_INTEL_CACHE_DIR"]) / "hooks" / f"s{i}").glob("start-*.json"))
        if settle:
            t._settled(m, inode)
        (uv.repo / t.DOC).write_text(BROKEN)
        timed(f"PostToolUse s{i} (start {start})", lambda: uv.hook("PostToolUse", f"s{i}", t.DOC))
        (uv.repo / t.DOC).write_text(t.GUIDE)
        t._settled(m, inode)


for k in range(3):
    s = time.monotonic()
    out = subprocess.run(["/usr/bin/git", "--version"], capture_output=True, text=True)
    print(f"/usr/bin/git --version #{k}: {time.monotonic() - s:.2f}s {out.stdout.strip()} {out.stderr.strip()}", flush=True)
print(subprocess.run(["which", "-a", "git"], capture_output=True, text=True).stdout, flush=True)
scenario("overlap", False, False)
scenario("overlap again", False, False)
