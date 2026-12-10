# /// script
# requires-python = ">=3.14"
# dependencies = []
# ///
"""Build stack-intel's sdist and wheel with a `locked` extra that pins the runtime dependencies.

The extra lists every package of the runtime closure at the version `uv.lock` holds, with its
platform marker, as `uv export` writes them, so `uvx 'stack-intel[locked]@X'` installs the set the
release was built and tested with, online or offline, whatever uv resolved elsewhere.

The extra is written into an export of the checkout's HEAD commit, never into the checkout: a
committed exact pin would stop `uv lock` from moving any runtime dependency, and `uv lock --check`
would fail. The build refuses a checkout whose tracked files differ from HEAD, so what ships is
the commit, and `uv export --locked` refuses a lock that no longer matches `pyproject.toml`.

    uv run scripts/build_locked.py [--out-dir DIR]

Writes to `<checkout>/dist` by default, as `uv build` does.
"""

import argparse
import io
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parent.parent
EXTRA = "locked"
TABLE = "[project.optional-dependencies]"


def locked_requirements(project: Path) -> list[str]:
    exported = subprocess.run(
        ["uv", "export", "--no-default-groups", "--no-emit-project", "--no-hashes", "--no-annotate", "--locked"],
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


class BuildError(Exception):
    pass


def export_head(checkout: Path, target: Path) -> None:
    changed = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=checkout,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    if changed:
        raise BuildError(f"tracked files differ from HEAD; commit or revert them first:\n{changed}")
    archive = subprocess.run(["git", "archive", "--format=tar", "HEAD"], cwd=checkout, capture_output=True, check=True)
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(target, filter="data")


def build(checkout: Path, out_dir: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="stack-intel-build-") as tmp:
        project = Path(tmp)
        export_head(checkout, project)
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
    except BuildError as error:
        sys.exit(f"build_locked: {error}")
    except subprocess.CalledProcessError as error:
        stderr = error.stderr.decode(errors="replace") if isinstance(error.stderr, bytes) else error.stderr or ""
        sys.exit(f"build_locked: {' '.join(map(str, error.cmd))} exited {error.returncode}\n{stderr}")


if __name__ == "__main__":
    main()
