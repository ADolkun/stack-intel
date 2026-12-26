"""A bug in the TypeScript helper is named by the scan, not read as a property of the frontend."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from test_route_map import FRONTEND, base_tree, write_tree

from stack_intel import route_map, ts_bridge


def test_a_bug_in_following_an_import_is_reported(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    helper = tmp_path / "ts"
    shutil.copytree(ts_bridge.HELPER_DIR, helper)
    api = helper / "tsapi.cjs"
    declarations = "  async declarationNodes() {\n"
    planted = '    if (this.name === "planted") throw new TypeError("planted bug");\n'
    source = api.read_text(encoding="utf-8")
    assert source.count(declarations) == 1
    api.write_text(source.replace(declarations, declarations + planted), encoding="utf-8")
    monkeypatch.setattr(ts_bridge, "HELPER", helper / ts_bridge.HELPER.name)
    repo = tmp_path / "repo"
    repo.mkdir()
    page = (
        'import { apiFetch } from "../lib/api";\nimport { planted } from "./paths";\n'
        "export const load = () => apiFetch(planted);\n"
    )
    write_tree(repo, base_tree(**{"app/paths.ts": 'export const planted = "/a";\n', "app/page.ts": page}))

    scan = route_map.scan_frontend(repo, FRONTEND, typescript_toolchain)

    assert any("planted bug" in problem.message for problem in scan.problems), scan.problems
