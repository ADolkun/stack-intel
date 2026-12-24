"""Check what a package index serves for a stack-intel release.

For each file of the release: the checksum the index lists, and the attestation that it was built
by this repository's release workflow in the environment of that index. The wheel must carry the
`locked` extra. Then the wheel runs with its dependencies from PyPI, and the release runs as
`stack-intel[locked]==<version>`, and both must report the version.

Exit status 1 when a check fails.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Mapping

REPOSITORY = "ADolkun/stack-intel"
INDEXES = {"pypi": "pypi.org", "testpypi": "test.pypi.org"}
WORKFLOW = "release.yml"


def fetch(url: str, accept: str | None = None) -> bytes:
    request = urllib.request.Request(url, headers={"Accept": accept} if accept else {})  # noqa: S310 -- the https URLs of PyPI and its files
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 -- the request built above
        return response.read()


def declared_repository(info: Mapping[str, object]) -> str:
    url = cast("Mapping[str, str]", info.get("project_urls") or {}).get("Repository", "")
    return url.removeprefix("https://github.com/").strip("/")


def publishers(provenance: Mapping[str, object]) -> list[Mapping[str, object]]:
    bundles = cast("list[Mapping[str, Mapping[str, object]]]", provenance.get("attestation_bundles", []))
    return [bundle.get("publisher", {}) for bundle in bundles]


def attestation_problem(provenance: Mapping[str, object], repo: str, environment: str) -> str | None:
    found = publishers(provenance)
    for publisher in found:
        if (
            publisher.get("kind") == "GitHub"
            and publisher.get("repository") == repo
            and publisher.get("workflow") == WORKFLOW
            and publisher.get("environment") == environment
        ):
            return None
    return f"no attestation from {repo} {WORKFLOW} in {environment}: {found}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("version")
    parser.add_argument("--index", choices=sorted(INDEXES), default="pypi")
    args = parser.parse_args()

    host = INDEXES[args.index]
    meta = json.loads(fetch(f"https://{host}/pypi/stack-intel/{args.version}/json"))
    info, files = meta["info"], meta["urls"]
    print(f"{info['name']} {info['version']} on {host}: requires-python {info['requires_python']}")
    declared = declared_repository(info)
    if declared != REPOSITORY:
        print(f"  mismatch: the metadata's Repository is {declared!r}; checking attestations from {REPOSITORY}")
    problems = []
    if not any(f["packagetype"] == "bdist_wheel" for f in files) or not any(f["packagetype"] == "sdist" for f in files):
        problems.append(f"expected a wheel and an sdist, found {[f['filename'] for f in files]}")

    with tempfile.TemporaryDirectory() as tmp:
        wheel = None
        for item in files:
            data = fetch(item["url"])
            path = Path(tmp) / item["filename"]
            path.write_bytes(data)
            ok = hashlib.sha256(data).hexdigest() == item["digests"]["sha256"]
            provenance_url = f"https://{host}/integrity/stack-intel/{args.version}/{item['filename']}/provenance"
            try:
                provenance = json.loads(fetch(provenance_url, "application/vnd.pypi.integrity.v1+json"))
                attested = attestation_problem(provenance, REPOSITORY, args.index)
            except OSError as exc:
                attested = f"no provenance: {exc}"
            print(
                f"  {item['filename']}: {item['size']} B, sha256 {'ok' if ok else 'MISMATCH'}, {attested or 'attested'}"
            )
            if not ok:
                problems.append(f"{item['filename']}: checksum mismatch")
            if attested:
                problems.append(f"{item['filename']}: {attested}")
            if item["packagetype"] == "bdist_wheel":
                wheel = path

        if wheel:
            with zipfile.ZipFile(wheel) as archive:
                (name,) = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
                metadata = archive.read(name).decode()
            if "Provides-Extra: locked" not in metadata.splitlines():
                problems.append(f"{wheel.name} has no locked extra")
            # PyPI is the index uv uses; a TestPyPI wheel is read from its download, since TestPyPI
            # does not hold the dependencies.
            locked = ["--find-links", tmp] if args.index == "testpypi" else []
            for what, launch in (
                ("the wheel with PyPI dependencies", ["--from", str(wheel)]),
                ("the locked release", [*locked, "--from", f"stack-intel[locked]=={args.version}"]),
            ):
                run = subprocess.run(
                    ["uvx", "--isolated", "--no-cache", *launch, "stack-intel", "--version"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                reported = run.stdout.strip()
                print(f"  {what} reports: {reported or run.stderr.strip()[-300:]}")
                if reported != f"stack-intel {args.version}":
                    problems.append(f"{what} reported {reported!r}")

    for problem in problems:
        print(f"FAIL {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
