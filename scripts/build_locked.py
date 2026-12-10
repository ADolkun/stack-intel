# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Build stack-intel's sdist and wheel with a `locked` extra that pins the runtime dependencies.

The extra lists every package of the runtime closure at the version `uv.lock` holds, with its
platform marker, as `uv export` writes them, so `uvx 'stack-intel[locked]@X'` installs the set the
release was built and tested with, online or offline, whatever uv resolved elsewhere.

The extra is written into a copy of the git-tracked project, never into the checkout: a committed
exact pin would stop `uv lock` from moving any runtime dependency, and `uv lock --check` would fail.

    uv run scripts/build_locked.py [--out-dir DIR]

Writes to `<checkout>/dist` by default, as `uv build` does.
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent
EXTRA = "locked"
TABLE = "[project.optional-dependencies]"


def locked_requirements(project: Path) -> list[str]:
    exported = subprocess.run(
        ["uv", "export", "--no-default-groups", "--no-emit-project", "--no-hashes", "--no-annotate", "--frozen"],
        cwd=project,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [line for line in exported.splitlines() if line.strip() and not line.startswith("#")]


def with_locked_extra(pyproject: str, requirements: list[str]) -> str:
    entries = "".join(f"    {json.dumps(requirement)},\n" for requirement in requirements)
    extra = f"{EXTRA} = [\n{entries}]\n"
    lines = pyproject.splitlines(keepends=True)
    if TABLE in (line.strip() for line in lines):
        at = next(i for i, line in enumerate(lines) if line.strip() == TABLE) + 1
        return "".join([*lines[:at], extra, *lines[at:]])
    separator = "" if pyproject.endswith("\n") else "\n"
    return f"{pyproject}{separator}\n{TABLE}\n{extra}"


def copy_tracked(checkout: Path, target: Path) -> None:
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=checkout, capture_output=True, check=True).stdout
    for rel in filter(None, listed.decode().split("\0")):
        source = checkout / rel
        if not source.exists() and not source.is_symlink():
            continue
        destination = target / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination, follow_symlinks=False)


def build(checkout: Path, out_dir: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="stack-intel-build-") as tmp:
        project = Path(tmp)
        copy_tracked(checkout, project)
        pyproject = project / "pyproject.toml"
        text = pyproject.read_text(encoding="utf-8")
        pyproject.write_text(with_locked_extra(text, locked_requirements(project)), encoding="utf-8")
        subprocess.run(["uv", "build", "--no-sources", "--out-dir", str(out_dir.resolve())], cwd=project, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out-dir", type=Path, default=CHECKOUT / "dist")
    args = parser.parse_args()
    try:
        build(CHECKOUT, args.out_dir)
    except subprocess.CalledProcessError as error:
        sys.exit(f"build_locked: {' '.join(map(str, error.cmd))} exited {error.returncode}\n{error.stderr or ''}")


if __name__ == "__main__":
    main()
