"""``[docs.home_paths]``: a ``~/`` path that a key maps is read as the repository path under the key's
directory, from the repository root alone. Each control keeps a lookup the docs check makes for other paths
(a tail match, a ``cd``, a skill's directory, the reader-path softening) from reaching a home path.
"""

from __future__ import annotations

import dataclasses
import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest
from doc_config import doc_config
from fixture_repo import git_init, hermetic_git
from test_doc_impact import CONFIG as IMPACT_CONFIG
from test_doc_impact import Run, _commit, _lines, _put
from test_doc_paths import checkout

from stack_intel import cli
from stack_intel.config import CONFIG_REL, load_config
from stack_intel.doc_refs import DocIndex, DocReport
from stack_intel.doc_rules import DocRefsConfig
from stack_intel.repo_files import list_repo_files

ROOT = {"~/code/sample": "."}
CONFIG = doc_config({"home_paths": ROOT})


def report_of(root: Path, config: DocRefsConfig = CONFIG) -> DocReport:
    return DocIndex(root).report(list_repo_files(root), [], [], [], [], frontend_available=True, config=config)


def verdicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    markdown: str,
    files: Mapping[str, str] | None = None,
    *,
    config: DocRefsConfig = CONFIG,
    doc: str = "docs/a.md",
) -> list[tuple[str, str]]:
    root = checkout(tmp_path, monkeypatch, {**(files or {}), doc: markdown})
    return sorted((ref.text, ref.status) for ref in report_of(root, config).docs[doc].references if ref.kind == "path")


def fix_of(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str, files: Mapping[str, str]) -> str | None:
    root = checkout(tmp_path, monkeypatch, {**files, "docs/a.md": markdown})
    (finding,) = (f for f in report_of(root).findings() if f.kind == "path")
    return finding.fix


def test_a_mapped_path_that_exists_is_ok_in_a_span_and_a_shell_fence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "Run `~/code/sample/scripts/x.py`.\n\n```sh\npython ~/code/sample/scripts/x.py\n```\n"
    found = verdicts(tmp_path, monkeypatch, markdown, {"scripts/x.py": ""})
    assert found == [("~/code/sample/scripts/x.py", "ok")] * 2


def test_a_mapped_path_that_is_missing_fails_with_its_fix_under_the_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "Run `~/code/sample/scripts/gone.py`.\n"
    assert verdicts(tmp_path, monkeypatch, markdown, {"tools/y.py": ""}) == [
        ("~/code/sample/scripts/gone.py", "missing")
    ]
    fix = fix_of(tmp_path / "again", monkeypatch, markdown, {"tools/y.py": ""})
    assert fix == "remove the mention, or restore ~/code/sample/scripts/gone.py"


def test_a_key_mapped_to_a_directory_reads_under_that_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = doc_config({"home_paths": {"~/.config/sample/rules": "rules"}})
    markdown = "`~/.config/sample/rules/a.md` and `~/.config/sample/rules/gone.md`.\n"
    assert verdicts(tmp_path, monkeypatch, markdown, {"rules/a.md": ""}, config=config) == [
        ("~/.config/sample/rules/a.md", "ok"),
        ("~/.config/sample/rules/gone.md", "missing"),
    ]


def test_a_mapped_fix_names_the_alias_where_the_directory_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = doc_config({"home_paths": {"~/.config/sample/rules": "rules"}})
    root = checkout(tmp_path, monkeypatch, {"rules/a.md": "", "docs/a.md": "`~/.config/sample/rules/gone.md`\n"})
    (finding,) = (f for f in report_of(root, config).findings() if f.kind == "path")
    assert finding.fix == "remove the mention, or restore ~/.config/sample/rules/gone.md"


def test_control_a_tail_match_does_not_make_a_mapped_path_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "Run `~/code/sample/scripts/x.py`.\n"
    assert verdicts(tmp_path, monkeypatch, markdown, {"tools/scripts/x.py": ""}) == [
        ("~/code/sample/scripts/x.py", "missing")
    ]


def test_control_a_cd_does_not_move_a_mapped_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "```sh\ncd web && python ~/code/sample/scripts/x.py\n```\n"
    found = verdicts(tmp_path, monkeypatch, markdown, {"scripts/x.py": "", "web/app.txt": ""})
    assert found == [("~/code/sample/scripts/x.py", "ok")]


def test_control_a_cd_does_not_make_a_mapped_path_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "```sh\ncd web && python ~/code/sample/scripts/x.py\n```\n"
    found = verdicts(tmp_path, monkeypatch, markdown, {"web/scripts/x.py": "", "scripts/other.py": ""})
    assert found == [("~/code/sample/scripts/x.py", "missing")]


SKILL = ".claude/skills/s/SKILL.md"
SKILL_CONFIG = dataclasses.replace(
    doc_config({"home_paths": ROOT, "rules": [{"paths": [SKILL], "checks": ["links", "paths"], "reason": "checked"}]}),
    agent_files=frozenset({SKILL}),
    skill_roots=(".claude/skills",),
)


def test_control_a_skill_directory_is_not_a_base_of_a_mapped_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "---\nname: s\ndescription: d\n---\nRun `~/code/sample/scripts/x.py`.\n"
    here = verdicts(tmp_path / "a", monkeypatch, markdown, {"scripts/x.py": ""}, config=SKILL_CONFIG, doc=SKILL)
    inside = verdicts(
        tmp_path / "b", monkeypatch, markdown, {".claude/skills/s/scripts/x.py": ""}, config=SKILL_CONFIG, doc=SKILL
    )
    assert here == [("~/code/sample/scripts/x.py", "ok")]
    assert inside == [("~/code/sample/scripts/x.py", "missing")]


def test_control_a_generated_protoc_output_is_not_a_missing_mapped_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "The stub is `~/code/sample/api/hello_grpc.pb.go`.\n"
    found = verdicts(tmp_path, monkeypatch, markdown, {"api/hello.proto": 'syntax = "proto3";\n'})
    assert found == [("~/code/sample/api/hello_grpc.pb.go", "not_checked")]


def test_control_a_generated_output_without_a_proto_source_is_still_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "The stub is `~/code/sample/api/hello_grpc.pb.go`.\n"
    assert verdicts(tmp_path, monkeypatch, markdown, {"api/other.txt": ""}) == [
        ("~/code/sample/api/hello_grpc.pb.go", "missing")
    ]


def test_control_a_code_file_spelling_a_missing_path_does_not_soften_a_home_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {"src/app.py": 'SCRIPT = "scripts/gone.py"\n', "scripts/other.py": ""}
    plain = verdicts(tmp_path / "a", monkeypatch, "Run `scripts/gone.py`.\n", files)
    mapped = verdicts(tmp_path / "b", monkeypatch, "Run `~/code/sample/scripts/gone.py`.\n", files)
    assert plain == [("scripts/gone.py", "not_checked")]
    assert mapped == [("~/code/sample/scripts/gone.py", "missing")]


def test_the_longest_key_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = doc_config({"home_paths": {"~/code/sample": ".", "~/code/sample/web": "frontend"}})
    markdown = "`~/code/sample/web/a.py` and `~/code/sample/web/b.py`.\n"
    found = verdicts(tmp_path, monkeypatch, markdown, {"frontend/a.py": "", "web/b.py": ""}, config=config)
    assert found == [("~/code/sample/web/a.py", "ok"), ("~/code/sample/web/b.py", "missing")]


def test_a_key_matches_whole_segments_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "`~/code/sampleX/scripts/a.py`\n"
    assert verdicts(tmp_path, monkeypatch, markdown, {"scripts/a.py": ""}) == [
        ("~/code/sampleX/scripts/a.py", "not_checked")
    ]


def test_a_bare_key_is_no_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert verdicts(tmp_path, monkeypatch, "In `~/code/sample` and `~/code/sample/`.\n", {"a.py": ""}) == []


UNMAPPED = "a home-directory path that no [docs] home_paths entry maps to this repository"
OTHER_USER = "a ~ path outside the repository"


def details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str, files: Mapping[str, str] | None = None
) -> list[tuple[str, str, str | None]]:
    root = checkout(tmp_path, monkeypatch, {**(files or {}), "docs/a.md": markdown})
    refs = report_of(root).docs["docs/a.md"].references
    return sorted((r.text, r.status, r.detail) for r in refs if r.kind == "path")


def test_an_unmapped_home_path_and_another_users_path_are_not_checked_with_their_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "Caches go to `~/.cache/tool/x/y` and the other user's `~other/x/y.py`.\n"
    assert details(tmp_path, monkeypatch, markdown) == [
        ("~/.cache/tool/x/y", "not_checked", UNMAPPED),
        ("~other/x/y.py", "not_checked", OTHER_USER),
    ]


def test_an_unmapped_home_path_in_a_shell_fence_is_not_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "```sh\ncp ~/.config/tool/rc.toml ~/.config/tool/rc.bak\n```\n"
    assert verdicts(tmp_path, monkeypatch, markdown) == [
        ("~/.config/tool/rc.bak", "not_checked"),
        ("~/.config/tool/rc.toml", "not_checked"),
    ]


@pytest.mark.parametrize("text", ["~/Downloads", "~/.zshrc", "~1.2.3", "~=1.2", "~/code/sample", "~/code/sample/"])
def test_a_home_mention_that_is_not_path_shaped_is_no_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    assert verdicts(tmp_path, monkeypatch, f"See `{text}` and `python {text}`.\n", {"a.py": ""}) == []


def test_a_different_home_directory_does_not_change_an_unmapped_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "elsewhere"
    (home / ".cache" / "tool" / "x").mkdir(parents=True)
    (home / ".cache" / "tool" / "x" / "y").write_text("", encoding="utf-8")
    markdown = "`~/.cache/tool/x/y`\n"
    before = verdicts(tmp_path / "a", monkeypatch, markdown)
    monkeypatch.setenv("HOME", str(home))
    after = verdicts(tmp_path / "b", monkeypatch, markdown)
    assert before == after == [("~/.cache/tool/x/y", "not_checked")]


def test_a_mapped_mention_keeps_its_verdict_beside_unmapped_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "`~/code/sample/scripts/x.py`, `~/code/sample/scripts/gone.py` and `~/.cache/tool/x/y`.\n"
    assert verdicts(tmp_path, monkeypatch, markdown, {"scripts/x.py": ""}) == [
        ("~/.cache/tool/x/y", "not_checked"),
        ("~/code/sample/scripts/gone.py", "missing"),
        ("~/code/sample/scripts/x.py", "ok"),
    ]


def test_an_unmapped_home_path_never_fails_without_a_home_paths_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = doc_config()
    found = verdicts(tmp_path, monkeypatch, "`~/code/sample/scripts/x.py` and `~root/a/b.py`.\n", config=config)
    assert found == [("~/code/sample/scripts/x.py", "not_checked"), ("~root/a/b.py", "not_checked")]


def test_a_rest_that_is_not_path_shaped_is_no_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert verdicts(tmp_path, monkeypatch, "See `~/code/sample/Makefile2`.\n", {"a.py": ""}) == []


def test_a_dot_dot_after_a_key_is_not_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = doc_config({"home_paths": {"~/.config/sample/rules": "rules"}})
    markdown = "`~/.config/sample/rules/../x.md`\n"
    assert verdicts(tmp_path, monkeypatch, markdown, {"x.md": ""}, config=config) == [
        ("~/.config/sample/rules/../x.md", "not_checked")
    ]


def test_a_glob_after_a_key_is_ok_when_it_matches_and_not_checked_when_it_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "`~/code/sample/scripts/*.py` and `~/code/sample/nothing/*.py`.\n"
    found = verdicts(tmp_path, monkeypatch, markdown, {"scripts/x.py": ""})
    assert found == [("~/code/sample/nothing/*.py", "not_checked"), ("~/code/sample/scripts/*.py", "ok")]


def test_a_brace_pattern_after_a_key_needs_every_alternative(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    markdown = "`~/code/sample/scripts/{a,b}.py` and `~/code/sample/scripts/{a,gone}.py`.\n"
    found = verdicts(tmp_path, monkeypatch, markdown, {"scripts/a.py": "", "scripts/b.py": ""})
    assert found == [("~/code/sample/scripts/{a,b}.py", "ok"), ("~/code/sample/scripts/{a,gone}.py", "not_checked")]


@pytest.mark.parametrize(("rest", "status"), [("scripts/<name>.py", "skipped"), ("scripts/a.py|b.py", "not_checked")])
def test_a_placeholder_or_alternatives_after_a_key_never_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rest: str, status: str
) -> None:
    found = verdicts(tmp_path, monkeypatch, f"`~/code/sample/{rest}`\n", {"tools/z.py": ""})
    assert found == [(f"~/code/sample/{rest}", status)]


WRITES = {
    "mkdir span": ("`mkdir -p ~/code/sample/notes/2024`", "notes", "~/code/sample/notes/2024"),
    "mkdir fence": ("```sh\nmkdir -p ~/code/sample/notes/2024\n```", "notes", "~/code/sample/notes/2024"),
    "touch fence": ("```sh\ntouch ~/code/sample/data/seed.json\n```", "data", "~/code/sample/data/seed.json"),
    "cp destination": (
        "```sh\ncp scripts/x.py ~/code/sample/backup/x.py\n```",
        "backup",
        "~/code/sample/backup/x.py",
    ),
    "text fence": (
        "```text\nwrote ~/code/sample/report/summary.json\n```",
        "report",
        "~/code/sample/report/summary.json",
    ),
    "console output": (
        "```console\n$ run\nsaved ~/code/sample/out/log.txt\n```",
        "out",
        "~/code/sample/out/log.txt",
    ),
}


@pytest.mark.parametrize("case", WRITES)
def test_a_path_a_fence_or_command_writes_in_a_directory_the_repository_lacks_is_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    markdown, _, text = WRITES[case]
    found = verdicts(tmp_path, monkeypatch, markdown, {"scripts/x.py": ""})
    assert (text, "missing") not in found
    assert not [f for f in found if f[0] == text]


def test_a_command_span_path_with_an_extension_in_a_directory_the_repository_lacks_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = verdicts(tmp_path, monkeypatch, "`touch ~/code/sample/data/seed.json`", {"scripts/x.py": ""})
    assert found == [("~/code/sample/data/seed.json", "skipped")]


def status_of(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, markdown: str, files: Mapping[str, str], config: DocRefsConfig
) -> list[str]:
    return [status for _, status in verdicts(tmp_path, monkeypatch, markdown, files, config=config)]


FORMS = {
    "fence": "```sh\n{} {}\n```",
    "text fence": "```text\nwrote {}\n```",
    "command span": "`{} {}`",
}


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize(
    ("rest", "files"),
    [
        ("nvm.sh", {"scripts/x.py": ""}),
        ("nvm.sh", {"nvm.sh": ""}),
        ("out/x.json", {"scripts/x.py": ""}),
        ("out/x.json", {"out/keep.txt": ""}),
        ("out/x.json", {"out/x.json": ""}),
        ("scripts/", {"scripts/x.py": ""}),
        ("scripts/gone/", {"scripts/x.py": ""}),
        ("../x.json", {"scripts/x.py": ""}),
    ],
)
def test_a_mapped_path_counts_as_the_same_path_written_from_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str, rest: str, files: Mapping[str, str]
) -> None:
    template = FORMS[form]
    texts = [
        template.format("touch", text) if "{} {}" in template else template.format(text)
        for text in (
            f"~/code/sample/{rest}",
            rest,
        )
    ]
    mapped = status_of(tmp_path / "a", monkeypatch, texts[0], files, CONFIG)
    plain = status_of(tmp_path / "b", monkeypatch, texts[1], files, CONFIG)
    assert mapped == plain


@pytest.mark.parametrize("case", WRITES)
def test_control_the_same_path_in_a_directory_the_repository_has_is_still_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    markdown, directory, text = WRITES[case]
    found = verdicts(tmp_path, monkeypatch, markdown, {"scripts/x.py": "", f"{directory}/keep.txt": ""})
    assert (text, "missing") in found


def test_a_whole_span_with_a_directory_the_repository_lacks_is_still_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = verdicts(tmp_path, monkeypatch, "See `~/code/sample/notes/2024/a.md`.\n", {"scripts/x.py": ""})
    assert found == [("~/code/sample/notes/2024/a.md", "missing")]


def test_a_directory_key_gates_a_fence_path_on_the_directory_under_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = doc_config({"home_paths": {"~/.config/sample/rules": "rules"}})
    markdown = "```sh\ntouch ~/.config/sample/rules/new/a.md\ntouch ~/.config/sample/rules/old/a.md\n```\n"
    found = verdicts(tmp_path, monkeypatch, markdown, {"rules/old/keep.md": "", "new/keep.md": ""}, config=config)
    assert found == [("~/.config/sample/rules/old/a.md", "missing")]


@pytest.mark.parametrize(
    ("mention", "file"),
    [("~/code/sample/scripts/run", "scripts/run.py"), ("~/code/sample/web/app", "web/app.ts")],
)
def test_control_a_path_is_not_ok_through_a_file_with_an_extension_added(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mention: str, file: str
) -> None:
    assert verdicts(tmp_path, monkeypatch, f"Run `{mention}`.\n", {file: ""}) == [(mention, "missing")]


def test_an_extensionless_file_and_a_directory_that_exist_are_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    markdown = "`~/code/sample/scripts/run` and `~/code/sample/web/`.\n"
    found = verdicts(tmp_path, monkeypatch, markdown, {"scripts/run": "", "web/app.ts": ""})
    assert found == [("~/code/sample/scripts/run", "ok"), ("~/code/sample/web/", "ok")]


def test_a_markdown_link_to_a_home_path_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = checkout(tmp_path, monkeypatch, {"a.md": "x\n", "docs/a.md": "See [x](~/code/sample/a.md).\n"})
    refs = [(r.kind, r.status) for r in report_of(root).docs["docs/a.md"].references]
    assert refs == [("link", "missing")]


def test_a_different_home_directory_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "elsewhere"
    (home / "code" / "sample" / "scripts").mkdir(parents=True)
    (home / "code" / "sample" / "scripts" / "x.py").write_text("", encoding="utf-8")
    markdown = "`~/code/sample/scripts/x.py`\n"
    before = verdicts(tmp_path / "a", monkeypatch, markdown, {"tools/y.py": ""})
    monkeypatch.setenv("HOME", str(home))
    after = verdicts(tmp_path / "b", monkeypatch, markdown, {"tools/y.py": ""})
    assert before == after == [("~/code/sample/scripts/x.py", "missing")]


def test_a_docs_table_holding_only_home_paths_maps_a_mention_in_an_agent_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = checkout(
        tmp_path,
        monkeypatch,
        {
            CONFIG_REL: '[docs.home_paths]\n"~/code/sample" = "."\n',
            "AGENTS.md": "Run `~/code/sample/scripts/x.py` and `~/code/sample/scripts/gone.py`.\n",
            "scripts/x.py": "",
        },
    )
    config = dataclasses.replace(
        DocRefsConfig.from_config(load_config(root), root), agent_files=frozenset({"AGENTS.md"})
    )
    found = sorted((r.text, r.status) for r in report_of(root, config).docs["AGENTS.md"].references if r.kind == "path")
    assert found == [("~/code/sample/scripts/gone.py", "missing"), ("~/code/sample/scripts/x.py", "ok")]


def test_an_ignore_entry_with_the_home_spelling_suppresses_a_mapped_missing_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = "~/code/sample/scripts/gone.py"
    config = doc_config(
        {"home_paths": ROOT, "ignore": [{"file": "docs/a.md", "kind": "path", "text": text, "reason": "a local copy"}]}
    )
    root = checkout(tmp_path, monkeypatch, {"docs/a.md": f"`{text}`\n", "tools/y.py": ""})
    assert [f for f in report_of(root, config).findings() if f.kind == "path"] == []


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = git_init(tmp_path / "repo")
    _put(root, ".stack-intel/config.toml", IMPACT_CONFIG + '\n[docs.home_paths]\n"~/code/sample" = "."\n')
    _put(root, "backend/svc/__init__.py", "")
    _put(root, "backend/svc/main.py", "from fastapi import FastAPI\n\napp = FastAPI()\n")
    _put(root, "scripts/x.py", "x = 1\n")
    _put(root, "tools/scripts/x.py", "x = 2\n")
    _put(root, "docs/api.md", "# API\n\nRun `~/code/sample/scripts/x.py` first.\n")
    _commit(root, "base")
    return root


@pytest.fixture
def run(repo: Path, capsys: pytest.CaptureFixture[str]) -> Run:
    def invoke(*args: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = cli.main(["doc-impact", "--repo-root", str(repo), *args])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return invoke


def test_deleting_the_file_a_home_path_names_breaks_the_mention(repo: Path, run: Run) -> None:
    (repo / "scripts/x.py").unlink()
    code, out, _ = run("--fail-on-broken")
    (line,) = _lines(out)
    assert line.startswith("docs/api.md:3: broken: `~/code/sample/scripts/x.py` (scripts/x.py was deleted)")
    assert code == 1


def test_deleting_a_file_the_home_path_never_resolved_to_breaks_nothing(repo: Path, run: Run) -> None:
    (repo / "tools/scripts/x.py").unlink()
    assert run("--fail-on-broken") == (0, "", "")


def test_the_rename_fix_of_a_home_mention_is_written_under_the_key(repo: Path, run: Run) -> None:
    (repo / "scripts/x.py").rename(repo / "scripts/y.py")
    _, out, _ = run()
    assert _lines(out) == [
        (
            "docs/api.md:3: broken: `~/code/sample/scripts/x.py` (scripts/x.py was renamed to scripts/y.py). "
            "Fix: renamed to ~/code/sample/scripts/y.py; point the mention at ~/code/sample/scripts/y.py"
        )
    ]


PLAIN_SKILL_CONFIG = dataclasses.replace(CONFIG, agent_files=frozenset({SKILL}), skill_roots=(".claude/skills",))
CUED_SKILL = (
    "---\nname: s\ndescription: d\n---\n"
    "In your project, run `~/code/sample/scripts/old.py`.\n\n"
    "Read `~/code/sample/scripts/never.py` or `scripts/old.py`.\n"
)


@pytest.mark.parametrize("state", ["committed", "uncommitted"])
def test_a_mapped_path_the_repository_had_fails_in_a_skill_and_one_it_never_had_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    root = checkout(tmp_path, monkeypatch, {"scripts/old.py": "x\n", SKILL: CUED_SKILL})
    (root / "scripts/old.py").rename(root / "scripts/new.py")
    if state == "committed":
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", "rename"], cwd=root, check=True)
    refs = report_of(root, PLAIN_SKILL_CONFIG).docs[SKILL].references
    assert sorted((ref.text, ref.status) for ref in refs if ref.kind == "path") == [
        ("scripts/old.py", "not_checked"),
        ("~/code/sample/scripts/never.py", "not_checked"),
        ("~/code/sample/scripts/old.py", "missing"),
    ]
