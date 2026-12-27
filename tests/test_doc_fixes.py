"""``doc_fixes``: the one change that makes each failing reference pass, over the
fixture repository of ``test_doc_refs`` with a fake git reader, and over a real
git repository for the renames.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Collection, Iterable, Sequence
from pathlib import Path
from typing import Any

import pytest
from doc_config import doc_config
from fixture_repo import hermetic_git, partial_clone
from test_doc_refs import PAGES, ROUTES, UNMOUNTED, build, disk_config, one, ref_findings, refs

from stack_intel import doc_queries, doc_refs, git_history, ts_bridge
from stack_intel.doc_fixes import CODE_PATHSPEC_GROUPS, FixBuilder, Typos
from stack_intel.doc_refs import DocIndex
from stack_intel.doc_rules import BROKEN_STATUSES
from stack_intel.git_history import Change, Rename
from stack_intel.git_history import history_cache_dir as real_history_cache_dir
from stack_intel.repo_files import list_repo_files

MAKEFILE = ".PHONY: lint format\nlint:\n\techo lint\nformat:\n\techo format\n"


class FakeHistory:
    """The git reader a report asks, answering from fixed tables and recording what it was asked."""

    full = True

    def __init__(self, renames: dict[str, Rename] | None = None, removals: dict[str, Change] | None = None) -> None:
        self.renames = renames or {}
        self.removals = removals or {}
        self.paths: list[str] = []
        self.prepared: list[str] = []
        self.searched: list[tuple[set[str], tuple[tuple[str, ...], ...]]] = []

    def renamed_path(self, path: str) -> Rename | None:
        self.paths.append(path)
        return self.renames.get(path)

    def renamed_paths(self, paths: Iterable[str]) -> None:
        self.prepared.extend(paths)

    def moved_from(
        self, folder: str, exists: Callable[[str], bool]
    ) -> tuple[list[str], dict[str, Rename | None]] | None:
        return None

    def find_removed(
        self, names: Iterable[str], groups: Sequence[Collection[str]], *, seconds: float | None = None
    ) -> None:
        self.searched.append((set(names), tuple(map(tuple, groups))))

    def removed(self, name: str) -> Change | None:
        return self.removals.get(name)

    def never_removed(self, name: str) -> bool:
        return name not in self.removals

    def never_in_code(self, names: Collection[str], pathspecs: Sequence[str]) -> set[str]:
        return set(names) - set(self.removals)


@pytest.fixture
def history(monkeypatch: pytest.MonkeyPatch) -> Callable[..., FakeHistory]:
    def install(**tables: Any) -> FakeHistory:
        fake = FakeHistory(**tables)
        monkeypatch.setattr(doc_refs, "HistoryReader", lambda *args, **kwargs: fake)
        return fake

    install()
    return install


def fixes(tmp_path: Path, markdown: str, **kw: Any) -> dict[str, str | None]:
    """The fix of each failing reference of ``docs/a.md``, by its text."""
    docs = {"docs/a.md": markdown, **kw.pop("docs", {})}
    report = build(tmp_path, docs, **kw)
    return {f.text: f.fix for f in ref_findings(report) if f.file == "docs/a.md"}


def test_a_path_the_commit_moved_unchanged_is_renamed(tmp_path: Path, history: Callable[..., FakeHistory]) -> None:
    fake = history(renames={"backend/gone.py": Rename("backend/gone.py", "backend/util.py", "4f2a9c1", 100)})
    assert fixes(tmp_path, "`backend/gone.py`\n") == {
        "backend/gone.py": "renamed to backend/util.py in 4f2a9c1; point the mention at backend/util.py"
    }
    assert fake.paths == ["backend/gone.py"]


def test_a_move_below_a_hundred_percent_is_only_possibly_a_rename(
    tmp_path: Path, history: Callable[..., FakeHistory]
) -> None:
    history(renames={"backend/gone.py": Rename("backend/gone.py", "backend/util.py", "4f2a9c1", 80)})
    assert fixes(tmp_path, "`backend/gone.py`\n") == {
        "backend/gone.py": (
            "possibly renamed to backend/util.py in 4f2a9c1 (80% similar); check, then point the mention there"
        )
    }


def test_a_rename_to_a_file_that_is_gone_again_is_ignored(tmp_path: Path, history: Callable[..., FakeHistory]) -> None:
    history(renames={"backend/gone.py": Rename("backend/gone.py", "backend/later_gone.py", "4f2a9c1", 100)})
    assert fixes(tmp_path, "`backend/gone.py`\n") == {
        "backend/gone.py": "remove the mention, or restore backend/gone.py"
    }


def test_the_only_tracked_file_with_that_name_is_offered(tmp_path: Path, history: Callable[..., FakeHistory]) -> None:
    assert fixes(tmp_path, "`backend/old/util.py`\n") == {
        "backend/old/util.py": "the only tracked util.py is backend/util.py; check, then point the mention there"
    }


def test_several_files_with_that_name_offer_nothing(tmp_path: Path, history: Callable[..., FakeHistory]) -> None:
    assert fixes(tmp_path, "`backend/old/page.tsx`\n") == {
        "backend/old/page.tsx": "remove the mention, or restore backend/old/page.tsx"
    }


def test_a_pattern_is_never_looked_up_in_git(tmp_path: Path, history: Callable[..., FakeHistory]) -> None:
    fake = history()
    assert fixes(tmp_path, "`backend/*.rs`\n") == {
        "backend/*.rs": "remove the mention, or add a file that matches backend/*.rs"
    }
    assert fake.paths == []


def test_a_link_is_fixed_like_a_path(tmp_path: Path, history: Callable[..., FakeHistory]) -> None:
    history(renames={"docs/old.md": Rename("docs/old.md", "docs/b.md", "4f2a9c1", 100)})
    assert fixes(tmp_path, "[x](old.md) [y](missing.md)\n") == {
        "old.md": "renamed to b.md in 4f2a9c1; point the mention at b.md",
        "missing.md": "remove the mention, or restore docs/missing.md",
    }


def test_a_link_above_the_root_is_a_github_page_with_no_fix(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "[z](../../outside.md)\n"})
    assert not ref_findings(report)
    assert [(r.status, r.detail) for r in refs(report, kind="link")] == [
        ("not_checked", "climbs above the repository root, to a GitHub page")
    ]


def test_a_moved_link_is_written_relative_to_its_doc_and_encoded_like_the_original(
    tmp_path: Path, history: Callable[..., FakeHistory]
) -> None:
    history(
        renames={
            "docs/old guide.md": Rename("docs/old guide.md", "docs/sub dir/new guide.md", "4f2a9c1", 100),
            "docs/plain.md": Rename("docs/plain.md", "docs/sub/plain.md", "4f2a9c1", 80),
            "docs/rooted.md": Rename("docs/rooted.md", "docs/sub/rooted.md", "4f2a9c1", 100),
            "docs/up.md": Rename("docs/up.md", "README.md", "4f2a9c1", 100),
        }
    )
    docs = {
        "docs/sub dir/new guide.md": "x\n",
        "docs/sub/plain.md": "x\n",
        "docs/sub/rooted.md": "x\n",
        "README.md": "x\n",
    }
    found = fixes(tmp_path, "[a](old%20guide.md) [b](plain.md) [c](/docs/rooted.md) [d](up.md)\n", docs=docs)
    assert found == {
        "old guide.md": "renamed to sub%20dir/new%20guide.md in 4f2a9c1; point the mention at sub%20dir/new%20guide.md",
        "plain.md": "possibly renamed to sub/plain.md in 4f2a9c1 (80% similar); check, then point the mention there",
        "/docs/rooted.md": "renamed to /docs/sub/rooted.md in 4f2a9c1; point the mention at /docs/sub/rooted.md",
        "up.md": "renamed to ../README.md in 4f2a9c1; point the mention at ../README.md",
    }


def test_a_link_to_the_only_other_file_with_that_name_is_written_relative_to_its_doc(
    tmp_path: Path, history: Callable[..., FakeHistory]
) -> None:
    found = fixes(tmp_path, "[x](old/util.py)\n")
    assert list(found.values()) == [
        "the only tracked util.py is ../backend/util.py; check, then point the mention there"
    ]


def test_a_rename_chain_is_followed_to_the_file_that_exists_and_is_as_sure_as_its_weakest_step(
    tmp_path: Path, history: Callable[..., FakeHistory]
) -> None:
    fake = history(
        renames={
            "backend/gone.py": Rename("backend/gone.py", "backend/mid.py", "1111111", 100),
            "backend/mid.py": Rename("backend/mid.py", "backend/util.py", "2222222", 90),
        }
    )
    assert fixes(tmp_path, "`backend/gone.py`\n") == {
        "backend/gone.py": (
            "possibly renamed to backend/util.py in 2222222 (90% similar); check, then point the mention there"
        )
    }
    assert fake.paths == ["backend/gone.py", "backend/mid.py"]


def test_a_rename_chain_stops_after_five_hops_and_at_a_loop(
    tmp_path: Path, history: Callable[..., FakeHistory]
) -> None:
    hops = {f"backend/h{i}.py": Rename(f"backend/h{i}.py", f"backend/h{i + 1}.py", "1111111", 100) for i in range(8)}
    hops["backend/gone.py"] = Rename("backend/gone.py", "backend/h0.py", "1111111", 100)
    hops["backend/h7.py"] = Rename("backend/h7.py", "backend/util.py", "1111111", 100)
    fake = history(renames=hops)
    assert fixes(tmp_path, "`backend/gone.py`\n") == {
        "backend/gone.py": "remove the mention, or restore backend/gone.py"
    }
    assert len(fake.paths) == 5

    loop = {
        "backend/gone.py": Rename("backend/gone.py", "backend/a.py", "1111111", 100),
        "backend/a.py": Rename("backend/a.py", "backend/gone.py", "1111111", 100),
    }
    fake = history(renames=loop)
    assert fixes(tmp_path, "`backend/gone.py`\n") == {
        "backend/gone.py": "remove the mention, or restore backend/gone.py"
    }
    assert fake.paths == ["backend/gone.py", "backend/a.py"]


def test_the_doc_itself_is_never_offered_as_the_only_file_with_its_name(
    tmp_path: Path, history: Callable[..., FakeHistory]
) -> None:
    found = fixes(tmp_path, "`docs/old/a.md`\n")
    assert list(found.values()) == ["remove the mention, or restore docs/old/a.md"]


def test_a_dot_slash_path_is_looked_up_from_every_directory_it_was_read_from(
    tmp_path: Path, history: Callable[..., FakeHistory]
) -> None:
    fake = history(renames={"backend/gone.py": Rename("backend/gone.py", "backend/moved.py", "4f2a9c1", 100)})
    found = fixes(tmp_path, "`./backend/gone.py`\n", docs={"backend/moved.py": "x\n"})
    assert fake.paths == ["docs/backend/gone.py", "backend/gone.py"]
    assert fake.prepared == ["docs/backend/gone.py", "backend/gone.py"]
    assert list(found.values()) == ["renamed to backend/moved.py in 4f2a9c1; point the mention at backend/moved.py"]


@pytest.mark.parametrize(
    ("markdown", "fix"),
    [
        ("[x](b.md#sectoin)", 'the target has #section (heading "Section")'),
        ("[x](b.md#zzzzzzzzzzzz)", "the target's headings are: #b-title, #section"),
        ("[x](#titel)\n\n# Title", 'the target has #title (heading "Title")'),
        ("[x](plain.md#nope)", "the target has no headings; drop the fragment"),
        ("[x](b.md#)", "drop the trailing #, or write the slug of a heading of the target after it"),
        ("[x](b.md?plain=1#L99)", "docs/b.md has 5 lines; point the fragment at one of them, or drop it"),
        ("[x](guide/#guid-home)", 'the target has #guide-home (heading "Guide Home")'),
    ],
)
def test_a_broken_anchor_names_the_closest_heading_or_the_headings(tmp_path: Path, markdown: str, fix: str) -> None:
    docs = {"docs/plain.md": "No headings here.\n", "docs/guide/README.md": "# Guide Home\n"}
    found = fixes(tmp_path, markdown + "\n", docs=docs)
    assert list(found.values()) == [fix]


@pytest.mark.parametrize(
    ("mention", "fix"),
    [
        (
            "POST /v1/appointments/{id}/checkout",
            "live route: POST /appointments/{appointment_id}/checkout",
        ),
        ("GET /nothing/here", "remove the mention, or add the route"),
        (
            "DELETE /appointments/{appointment_id}/checkout",
            "served with POST; write POST /appointments/{appointment_id}/checkout",
        ),
        (
            "DELETE /appointments/{appointment_id}/drive-report",
            "served with GET, POST; write one of them before /appointments/{appointment_id}/drive-report",
        ),
        (
            "POST /appointments/checkout",
            (
                "only /appointments/{appointment_id} fits, by filling {appointment_id} with a word; "
                "write a value or the template"
            ),
        ),
        (
            "GET /legacy/thing",
            (
                "GET /legacy/thing is defined but its router is not mounted (backend/util.py:1); mount it or drop "
                "the mention"
            ),
        ),
    ],
)
def test_a_failing_route_names_the_live_route_or_what_to_change(tmp_path: Path, mention: str, fix: str) -> None:
    found = fixes(tmp_path, f"`{mention}`\n")
    assert list(found.values()) == [fix]


def test_a_root_catch_all_is_named_as_the_only_route_that_takes_the_path(tmp_path: Path) -> None:
    catch_all = {"kind": "http", "file": "backend/app.py", "method": "GET", "path": "/{full_path:path}", "line": 5}
    assert fixes(tmp_path, "`POST /widgets/1`\n", routes=[catch_all]) == {
        "POST /widgets/1": "only the catch-all GET /{full_path:path} takes it"
    }


def test_a_live_route_is_listed_before_a_catch_all_that_serves_another_method(tmp_path: Path) -> None:
    catch_all = {"kind": "http", "file": "backend/app.py", "method": "GET", "path": "/{full_path:path}", "line": 5}
    found = fixes(tmp_path, "`POST /v1/appointments/{id}/checkout`\n", routes=[*ROUTES, catch_all])
    assert list(found.values()) == ["live route: POST /appointments/{appointment_id}/checkout"]


def test_a_tail_several_routes_end_with_asks_for_the_full_path(tmp_path: Path) -> None:
    routes = [
        {"kind": "http", "file": "backend/app.py", "method": "POST", "path": "/orders/{id}/ship", "line": 5},
        {"kind": "http", "file": "backend/app.py", "method": "POST", "path": "/parcels/{id}/ship", "line": 9},
    ]
    assert fixes(tmp_path, "`POST .../ship`\n", routes=routes) == {
        "POST .../ship": "qualify it: POST /orders/{id}/ship, POST /parcels/{id}/ship"
    }


def test_a_page_that_a_word_fills_names_its_parameter(tmp_path: Path) -> None:
    found = fixes(tmp_path, "`/articles/compare-x`\n", routes=[])
    assert list(found.values()) == [
        "only the page /articles/[id] fits, by filling [id] with a word; write a value or the template"
    ]


def test_a_removed_symbol_names_its_commit_and_a_close_name_the_commit_added(
    tmp_path: Path, history: Callable[..., FakeHistory]
) -> None:
    fake = history(removals={"fetch_user": Change("4f2a9c1", "2026-01-02", ("fetch_account", "unrelated"))})
    assert fixes(tmp_path, "`fetch_user()`\n") == {
        "fetch_user()": (
            "removed in 4f2a9c1, which added fetch_account; check whether the mention should name fetch_account"
        )
    }
    assert fake.searched == [({"fetch_user"}, CODE_PATHSPEC_GROUPS)]


def test_a_removed_symbol_without_a_close_addition_says_when_it_went(
    tmp_path: Path, history: Callable[..., FakeHistory]
) -> None:
    history(removals={"fetch_user": Change("4f2a9c1", "2026-01-02", ("unrelated",))})
    assert fixes(tmp_path, "`fetch_user()`\n") == {
        "fetch_user()": "removed in 4f2a9c1 (2026-01-02); remove the mention"
    }


def test_a_symbol_git_knows_nothing_about_gets_a_close_name_or_the_ignore_hint(
    tmp_path: Path, history: Callable[..., FakeHistory]
) -> None:
    assert fixes(tmp_path, "`_helpr()` `zzzzqqqq()`\n") == {
        "_helpr()": "did you mean _helper?",
        "zzzzqqqq()": "remove the mention, or ignore it with a reason in [[docs.ignore]]",
    }


@pytest.mark.parametrize(
    ("word", "name", "typo"),
    [
        ("_helpr", "_helper", True),
        ("fetch_userr", "fetch_user", True),
        ("biuld", "build", True),
        ("lnit", "lint", True),
        ("getUsr", "getUser", True),
        ("get_addres", "get_address", True),
        ("create", "created", False),
        ("decode", "decoder", False),
        ("UsersRepository", "UserRepository", False),
        ("count_user_by_day", "count_users_by_day", False),
        ("lint", "list", False),
        ("lnt", "lint", False),
        ("min", "main", False),
        ("add", "ad", False),
        ("getName", "setName", False),
        ("parse_config", "parse_conflict", False),
        ("load_v1", "load_v2", False),
        ("step", "step2", False),
        ("v12", "v21", False),
        ("load_v1_2", "load_v12", False),
        ("get_user", "getUser", False),
        ("UtcNow", "_utc_now", False),
        ("MaxValue", "MAX_VALUE", False),
        ("BigInt", "bigint", False),
        ("IClock", "Clock", False),
        ("AsyncCommand", "syncCommand", False),
        ("run_async", "run_sync", False),
        ("fetch_user", "etch_user", False),
        ("get_user", "get_users", False),
        ("loads", "load", False),
        ("test-unit", "test:unit", False),
    ],
)
def test_only_a_typo_of_a_name_is_suggested(word: str, name: str, *, typo: bool) -> None:
    assert Typos([name, "unrelated_name"]).of(word) == ([name] if typo else [])


@pytest.mark.parametrize(
    ("word", "names", "suggested"),
    [
        ("test-unit", ["test:unit"], ["test:unit"]),
        ("type-check", ["typecheck"], ["typecheck"]),
        ("release-1.12", ["release-11.2"], []),
        ("build-docs", ["build-doc", "build_docs"], ["build_docs"]),
        ("tset-unit", ["test-unit", "tset:unit"], ["tset:unit", "test-unit"]),
    ],
)
def test_a_command_may_also_differ_in_its_separators(word: str, names: list[str], suggested: list[str]) -> None:
    assert Typos(names, separators=True).of(word) == suggested


def test_a_name_the_code_spells_is_not_called_a_typo(tmp_path: Path, history: Callable[..., FakeHistory]) -> None:
    history()
    mention = "AppointmentService.aprove"
    found = fixes(tmp_path, f"`{mention}()` `_helpr()`\n", docs={"backend/words.py": "aprove = 1\n"})
    assert found == {
        f"{mention}()": "remove the mention, or ignore it with a reason in [[docs.ignore]]",
        "_helpr()": "did you mean _helper?",
    }


def test_a_dotted_symbol_is_searched_by_its_last_part(tmp_path: Path, history: Callable[..., FakeHistory]) -> None:
    fake = history()
    fixes(tmp_path, "`AppointmentService.cancel()`\n")
    assert fake.searched == [({"cancel"}, CODE_PATHSPEC_GROUPS)]


def test_a_misspelled_target_script_or_task_names_the_close_one(tmp_path: Path) -> None:
    docs = {"Makefile": MAKEFILE, "package.json": '{"scripts": {"lint": "x", "build": "y"}}\n'}
    assert fixes(tmp_path, "`make lnit` `npm run biuld`\n", docs=docs) == {
        "make lnit": "did you mean make lint?",
        "npm run biuld": "did you mean npm run build?",
    }


def test_an_unknown_command_names_the_file_to_define_it_in(tmp_path: Path) -> None:
    docs = {"Makefile": MAKEFILE, "package.json": '{"scripts": {"lint": "x"}}\n'}
    assert fixes(tmp_path, "`make deploy-everything` `pnpm run ship-it`\n", docs=docs) == {
        "make deploy-everything": "define deploy-everything in Makefile, or remove the mention",
        "pnpm run ship-it": "define ship-it in package.json, or remove the mention",
    }


def test_node_and_file_runs_name_what_to_run_or_create(tmp_path: Path) -> None:
    docs = {"package.json": '{"scripts": {"lint": "x", "build": "y"}}\n', "tools/notes.txt": ""}
    text = "`node --run biuld` `node --run deploy` `cd tools && node server.js` `cd tools && uv run tool.py`\n"
    assert fixes(tmp_path, text, docs=docs) == {
        "node --run biuld": "did you mean node --run build?",
        "node --run deploy": "define deploy in package.json, or remove the mention",
        "node server.js": "create server.js, or remove the mention",
        "uv run tool.py": "create tool.py, or remove the mention",
    }


def test_an_unused_ignore_entry_is_fixed_by_deleting_it(tmp_path: Path) -> None:
    cfg = disk_config(
        tmp_path / "repo",
        ignore=[
            {"file": "docs/a.md", "kind": "route", "text": "GET /gone", "reason": "illustrative"},
            {"file": "docs/a.md", "kind": "symbol", "text": "_never()", "reason": "no such mention"},
        ],
    )
    report = build(tmp_path, {"docs/a.md": "`GET /gone`\n"}, cfg=cfg)
    assert [f.fix for f in ref_findings(report)] == ["delete the [[docs.ignore]] entry #2"]


def test_an_orphan_is_fixed_by_linking_it(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/orphan.md": "# Orphan\n"})
    (orphan,) = [f for f in report.findings() if f.file == "docs/orphan.md"]
    assert orphan.fix == "link docs/orphan.md from docs/README.md or from a page reachable from it"


def test_every_broken_status_has_a_fix_row() -> None:
    unused: Any = None
    builder = FixBuilder(unused, unused, unused, unused, unused, unused, unused, unused)
    assert {status for _, status in builder.rows} >= BROKEN_STATUSES


MIXED = """\
[a](missing.md) [b](b.md#nope) [c](../../outside.md)

`backend/gone.py` `backend/*.rs`

`GET /gone` `DELETE /appointments/{appointment_id}/checkout` `POST /appointments/checkout` `GET /legacy/thing`

`fetch_user()` `AppointmentService.cancel()`

`make nothing` `npm run nothing`
"""


def test_every_failing_reference_of_every_kind_carries_a_fix(
    tmp_path: Path, history: Callable[..., FakeHistory]
) -> None:
    docs = {"Makefile": MAKEFILE, "package.json": '{"scripts": {"lint": "x"}}\n'}
    report = build(tmp_path, {"docs/a.md": MIXED, **docs})
    broken = [ref for ref in refs(report) if ref.status in BROKEN_STATUSES]
    assert {ref.kind for ref in broken} == {"link", "path", "route", "symbol", "command"}
    assert [ref.text for ref in broken if not ref.fix] == []
    assert all(ref.fix is None for ref in refs(report) if ref.status not in BROKEN_STATUSES)
    assert all(finding.fix for finding in report.findings())


def statuses(report: doc_refs.DocReport) -> list[tuple[str, str, str]]:
    return [(ref.doc, ref.text, ref.status) for entry in report.docs.values() for ref in entry.references]


def test_what_git_says_changes_the_fix_and_never_a_status(tmp_path: Path, history: Callable[..., FakeHistory]) -> None:
    docs = {"docs/a.md": MIXED, "Makefile": MAKEFILE}
    history()
    plain = build(tmp_path / "plain", docs)
    history(
        renames={"docs/missing.md": Rename("docs/missing.md", "docs/b.md", "4f2a9c1", 100)},
        removals={"fetch_user": Change("4f2a9c1", "2026-01-02", ())},
    )
    informed = build(tmp_path / "informed", docs)
    assert statuses(plain) == statuses(informed)
    assert [r.fix for r in refs(plain)] != [r.fix for r in refs(informed)]


def _commit(root: Path, message: str) -> str:
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=root, check=True)
    return subprocess.run(
        ["git", "log", "-1", "--format=%h"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


GUIDE = "".join(f"line {n} of the install guide\n" for n in range(1, 11))


def _real_report(root: Path) -> doc_refs.DocReport:
    return DocIndex(root).report(
        list_repo_files(root),
        ROUTES,
        UNMOUNTED,
        [],
        [],
        frontend_available=True,
        config=doc_config({"reachability": None}),
        pages=PAGES,
    )


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    hermetic_git(monkeypatch, tmp_path / "home")
    root = tmp_path / "git"
    (root / "docs").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / "docs" / "install.md").write_text(GUIDE, encoding="utf-8")
    (root / "docs" / "a.md").write_text("See `docs/install.md` and [setup](install.md).\n", encoding="utf-8")
    _commit(root, "docs")
    return root


def _fix_texts(report: doc_refs.DocReport) -> list[str | None]:
    return [f.fix for f in report.findings() if f.file == "docs/a.md"]


def test_a_real_move_is_found_and_offered_at_a_hundred_percent(checkout: Path) -> None:
    (checkout / "docs" / "setup").mkdir()
    subprocess.run(["git", "mv", "docs/install.md", "docs/setup/install.md"], cwd=checkout, check=True)
    sha = _commit(checkout, "move")
    assert _fix_texts(_real_report(checkout)) == [
        f"renamed to setup/install.md in {sha}; point the mention at setup/install.md",
        f"renamed to docs/setup/install.md in {sha}; point the mention at docs/setup/install.md",
    ]


def test_a_real_move_with_edits_is_only_possibly_a_rename(checkout: Path) -> None:
    (checkout / "docs" / "setup").mkdir()
    subprocess.run(["git", "mv", "docs/install.md", "docs/setup/install.md"], cwd=checkout, check=True)
    (checkout / "docs" / "setup" / "install.md").write_text(
        GUIDE.replace("line 9", "changed 9").replace("line 10", "changed 10"), encoding="utf-8"
    )
    _commit(checkout, "move and edit")
    texts = _fix_texts(_real_report(checkout))
    assert len(texts) == 2
    assert [t.split(" in ")[0] for t in map(str, texts)] == [
        "possibly renamed to setup/install.md",
        "possibly renamed to docs/setup/install.md",
    ]
    assert all("% similar); check, then point the mention there" in str(t) for t in texts)


def test_a_real_deletion_is_not_a_rename(checkout: Path) -> None:
    subprocess.run(["git", "rm", "-q", "docs/install.md"], cwd=checkout, check=True)
    _commit(checkout, "delete")
    assert _fix_texts(_real_report(checkout)) == [
        "remove the mention, or restore docs/install.md",
        "remove the mention, or restore docs/install.md",
    ]


def test_a_shallow_clone_and_a_spent_budget_keep_every_status_and_lose_only_the_git_fix(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (checkout / "docs" / "setup").mkdir()
    subprocess.run(["git", "mv", "docs/install.md", "docs/setup/install.md"], cwd=checkout, check=True)
    sha = _commit(checkout, "move")
    full = _real_report(checkout)
    assert _fix_texts(full) == [
        f"renamed to setup/install.md in {sha}; point the mention at setup/install.md",
        f"renamed to docs/setup/install.md in {sha}; point the mention at docs/setup/install.md",
    ]

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{checkout}", str(clone)], check=True)
    (clone / "docs" / "a.md").write_text("See `docs/install.md` and [setup](install.md).\n", encoding="utf-8")
    shallow = _real_report(clone)
    weaker = "the only tracked install.md is docs/setup/install.md; check, then point the mention there"
    weaker_link = weaker.replace("docs/setup", "setup")
    assert _fix_texts(shallow) == [weaker_link, weaker]
    assert statuses(full) == statuses(shallow)

    real = git_history.HistoryReader
    monkeypatch.setattr(doc_refs, "HistoryReader", lambda root, **kw: real(root, budget=git_history.Budget(0)))
    spent = _real_report(checkout)
    assert _fix_texts(spent) == [weaker_link, weaker]
    assert statuses(full) == statuses(spent)


def test_a_partial_clone_without_its_remote_gives_the_fix_without_git_and_never_fetches(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (checkout / "docs" / "a.md").write_text("`docs/install.md` `fetch_user()`\n", encoding="utf-8")
    (checkout / "docs" / "code.py").write_text("def fetch_user():\n    pass\n", encoding="utf-8")
    _commit(checkout, "add")
    (checkout / "docs" / "code.py").write_text("", encoding="utf-8")
    dropped = _commit(checkout, "drop")
    (checkout / "docs" / "setup").mkdir()
    subprocess.run(["git", "mv", "docs/install.md", "docs/setup/install.md"], cwd=checkout, check=True)
    moved = _commit(checkout, "move")
    full = _real_report(checkout)
    assert _fix_texts(full) == [
        f"renamed to docs/setup/install.md in {moved}; point the mention at docs/setup/install.md",
        f"removed in {dropped} ({_today(checkout)}); remove the mention",
    ]

    clone = partial_clone(checkout, tmp_path / "partial")
    assert git_history.history_state(clone) == "partial"
    checkout.rename(tmp_path / "gone")
    trace = tmp_path / "trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    partial = _real_report(clone)
    assert _fix_texts(partial) == [
        "the only tracked install.md is docs/setup/install.md; check, then point the mention there",
        "remove the mention, or ignore it with a reason in [[docs.ignore]]",
    ]
    assert statuses(full) == statuses(partial)
    assert trace.read_text()
    assert not re.search(r"\bfetch\b", trace.read_text())


def test_the_history_cache_lives_outside_the_repository(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "elsewhere"
    monkeypatch.setattr(git_history, "history_cache_dir", lambda root: cache)
    (checkout / "docs" / "a.md").write_text("`fetch_user()`\n", encoding="utf-8")
    (checkout / "docs" / "code.py").write_text("def fetch_user():\n    pass\n", encoding="utf-8")
    _commit(checkout, "add")
    (checkout / "docs" / "code.py").write_text("", encoding="utf-8")
    sha = _commit(checkout, "drop")
    report = _real_report(checkout)
    assert _fix_texts(report) == [f"removed in {sha} ({_today(checkout)}); remove the mention"]
    assert list(cache.glob("removed-*.json"))
    assert not list((checkout / ".git").glob("removed-*"))


def _status(root: Path) -> str:
    return subprocess.run(
        ["git", "status", "--porcelain", "--ignored"], cwd=root, check=True, capture_output=True, text=True
    ).stdout


def test_a_history_cache_inside_the_repository_is_not_written(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (checkout / "docs" / "a.md").write_text("`fetch_user()`\n", encoding="utf-8")
    (checkout / "docs" / "code.py").write_text("def fetch_user():\n    pass\n", encoding="utf-8")
    _commit(checkout, "add")
    (checkout / "docs" / "code.py").write_text("", encoding="utf-8")
    _commit(checkout, "drop")
    before = _status(checkout)

    monkeypatch.setattr(git_history, "history_cache_dir", real_history_cache_dir)
    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(tmp_path / "elsewhere"))
    uncached_fixes = _fix_texts(_real_report(checkout))
    assert list((tmp_path / "elsewhere" / "history").glob("removed-*.json"))

    monkeypatch.setenv(ts_bridge.CACHE_ENV, str(checkout / ".stack-cache"))
    assert _fix_texts(_real_report(checkout)) == uncached_fixes
    assert not (checkout / ".stack-cache").exists()
    assert _status(checkout) == before


def _today(root: Path) -> str:
    return subprocess.run(
        ["git", "log", "-1", "--format=%cs"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_a_lookup_row_carries_the_fix_of_a_failing_mention_only(tmp_path: Path) -> None:
    report = build(tmp_path, {"docs/a.md": "`backend/gone.py` `backend/app.py`\n"})
    lookup = doc_queries.doc_refs_lookup(report, limit=None, file="backend/app.py")
    gone = doc_queries.doc_refs_lookup(report, limit=None, doc="docs/a.md")
    assert gone.references is not None
    rows = {row["text"]: row["fix"] for row in gone.references.items if row["kind"] == "path"}
    assert rows == {"backend/gone.py": "remove the mention, or restore backend/gone.py", "backend/app.py": None}
    assert lookup.mentions is not None
    assert [row["fix"] for row in lookup.mentions.items] == [None]


def test_a_removed_config_key_is_not_a_removed_definition(checkout: Path) -> None:
    (checkout / "docs" / "a.md").write_text("`fetch_user()`\n", encoding="utf-8")
    (checkout / "settings.toml").write_text("fetch_user = 1\n", encoding="utf-8")
    _commit(checkout, "add")
    (checkout / "settings.toml").write_text("", encoding="utf-8")
    _commit(checkout, "drop")
    assert _fix_texts(_real_report(checkout)) == ["remove the mention, or ignore it with a reason in [[docs.ignore]]"]


def _path_statuses(report: doc_refs.DocReport) -> dict[str, tuple[str, str | None]]:
    return {r.text: (r.status, r.detail) for r in report.docs["docs/a.md"].references if r.kind == "path"}


def test_a_sentence_about_another_repository_never_hides_a_path_this_repository_had(checkout: Path) -> None:
    subprocess.run(["git", "rm", "-q", "docs/install.md"], cwd=checkout, check=True)
    _commit(checkout, "delete")
    (checkout / "docs" / "a.md").write_text(
        "The upstream project's `docs/install.md`.\n\nThe upstream project's `docs/never.md`.\n", encoding="utf-8"
    )
    _commit(checkout, "doc")
    found = _path_statuses(_real_report(checkout))
    assert found["docs/install.md"][0] == "missing"
    assert found["docs/never.md"] == ("not_checked", "the sentence places it in another repository")


@pytest.mark.parametrize(
    ("filter_spec", "verdict"),
    [("blob:none", "missing"), ("blob:limit=1", "missing"), ("tree:0", "not_checked")],
)
def test_a_partial_clone_judges_a_path_this_repository_had_like_a_full_one_where_it_keeps_the_trees(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filter_spec: str, verdict: str
) -> None:
    subprocess.run(["git", "rm", "-q", "docs/install.md"], cwd=checkout, check=True)
    (checkout / "docs" / "a.md").write_text("The upstream project's `docs/install.md`.\n", encoding="utf-8")
    _commit(checkout, "delete")
    subprocess.run(["git", "config", "uploadpack.allowFilter", "true"], cwd=checkout, check=True)
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", f"--filter={filter_spec}", "--no-local", f"file://{checkout}", str(clone)], check=True
    )
    assert _path_statuses(_real_report(checkout))["docs/install.md"][0] == "missing"
    checkout.rename(tmp_path / "gone")
    trace = tmp_path / "trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    assert _path_statuses(_real_report(clone))["docs/install.md"][0] == verdict
    assert not re.search(r"\bfetch\b", trace.read_text())


def test_a_shallow_clone_cannot_tell_so_the_sentence_still_explains_the_path_away(
    checkout: Path, tmp_path: Path
) -> None:
    subprocess.run(["git", "rm", "-q", "docs/install.md"], cwd=checkout, check=True)
    (checkout / "docs" / "a.md").write_text("The upstream project's `docs/install.md`.\n", encoding="utf-8")
    _commit(checkout, "delete")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{checkout}", str(clone)], check=True)
    assert _path_statuses(_real_report(clone))["docs/install.md"][0] == "not_checked"
    assert _path_statuses(_real_report(checkout))["docs/install.md"][0] == "missing"


def test_a_path_history_never_held_is_not_to_be_restored(checkout: Path) -> None:
    (checkout / "docs" / "a.md").write_text("[the example](never.py)\n", encoding="utf-8")
    assert _fix_texts(_real_report(checkout)) == ["remove the mention, or add docs/never.py"]


def test_the_one_file_under_the_next_number_is_named(checkout: Path) -> None:
    (checkout / "docs" / "0114_add_widget.py").write_text("\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=checkout, check=True)
    (checkout / "docs" / "a.md").write_text("[migration](0113_add_widget.py)\n", encoding="utf-8")
    assert _fix_texts(_real_report(checkout)) == [
        "0114_add_widget.py is there now; check, then point the mention at it"
    ]


def test_a_word_bookmark_a_converter_kept_is_not_a_broken_anchor(checkout: Path) -> None:
    (checkout / "docs" / "a.md").write_text("[scope](#_Toc104357913) and [other](#nope)\n", encoding="utf-8")
    assert [f.message.split(" (")[0] for f in _real_report(checkout).findings() if f.file == "docs/a.md"] == [
        "broken anchor: #nope"
    ]


@pytest.mark.parametrize("name", ["roadmap.md", "03-01-weekly.md"])
def test_a_file_of_another_year_is_not_offered_as_the_renumbered_one(tmp_path: Path, name: str) -> None:
    report = build(tmp_path, {"docs/a.md": f"[r](2025-{name})\n", f"docs/2024-{name}": "# R\n"})
    assert "is there now" not in (one(report, "link").fix or "")


def test_a_deleted_file_named_by_the_end_of_its_path_is_to_be_restored(checkout: Path) -> None:
    (checkout / "src" / "pkg" / "utils").mkdir(parents=True)
    (checkout / "src" / "pkg" / "utils" / "helpers.py").write_text("\n", encoding="utf-8")
    (checkout / "src" / "pkg" / "kept.py").write_text("\n", encoding="utf-8")
    _commit(checkout, "add")
    subprocess.run(["git", "rm", "-q", "src/pkg/utils/helpers.py"], cwd=checkout, check=True)
    (checkout / "docs" / "a.md").write_text("`pkg/utils/helpers.py`\n", encoding="utf-8")
    _commit(checkout, "delete")
    fixes = [fix for fix in _fix_texts(_real_report(checkout)) if fix]
    assert [fix.split(" (")[0] for fix in fixes] == ["remove the mention, or restore pkg/utils/helpers.py"]


def _folder_checkout(checkout: Path) -> None:
    (checkout / "docs" / "specs" / "api").mkdir(parents=True)
    (checkout / "docs" / "specs" / "a.json").write_text('{"a": 1}\n', encoding="utf-8")
    (checkout / "docs" / "specs" / "api" / "b.json").write_text('{"b": 2}\n', encoding="utf-8")
    (checkout / "docs" / "a.md").write_text("See [specs](specs/).\n", encoding="utf-8")
    _commit(checkout, "specs")


@pytest.mark.parametrize("committed", [True, False])
def test_a_folder_whose_files_all_moved_together_is_renamed(checkout: Path, committed: bool) -> None:
    _folder_checkout(checkout)
    subprocess.run(["git", "mv", "docs/specs", "specs"], cwd=checkout, check=True)
    where = f" in {_commit(checkout, 'move')}" if committed else ", not committed yet"
    assert _fix_texts(_real_report(checkout)) == [f"renamed to ../specs/{where}; point the mention at ../specs/"]


def test_a_folder_that_moved_twice_is_followed(checkout: Path) -> None:
    _folder_checkout(checkout)
    subprocess.run(["git", "mv", "docs/specs", "specs"], cwd=checkout, check=True)
    _commit(checkout, "move")
    subprocess.run(["git", "mv", "specs", "contracts"], cwd=checkout, check=True)
    sha = _commit(checkout, "move again")
    assert _fix_texts(_real_report(checkout)) == [
        f"renamed to ../contracts/ in {sha}; point the mention at ../contracts/"
    ]


@pytest.mark.parametrize("committed", [True, False])
@pytest.mark.parametrize("spoil", ["delete", "rename_inside", "split"])
def test_a_folder_that_did_not_move_as_one_names_no_new_folder(checkout: Path, spoil: str, committed: bool) -> None:
    _folder_checkout(checkout)
    subprocess.run(["git", "mv", "docs/specs", "specs"], cwd=checkout, check=True)
    if spoil == "delete":
        subprocess.run(["git", "rm", "-q", "-f", "specs/a.json"], cwd=checkout, check=True)
    elif spoil == "rename_inside":
        subprocess.run(["git", "mv", "specs/a.json", "specs/c.json"], cwd=checkout, check=True)
    else:
        (checkout / "other").mkdir()
        subprocess.run(["git", "mv", "specs/a.json", "other/a.json"], cwd=checkout, check=True)
    if committed:
        _commit(checkout, "move")
    assert [text for text in _fix_texts(_real_report(checkout)) if "renamed to" in str(text)] == []


def _write(checkout: Path, *paths: str) -> None:
    for path in paths:
        (checkout / path).parent.mkdir(parents=True, exist_ok=True)
        (checkout / path).write_text(f"{path}\n", encoding="utf-8")


def _move(checkout: Path, *moves: tuple[str, str]) -> None:
    for old, new in moves:
        (checkout / new).parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "mv", old, new], cwd=checkout, check=True)


@pytest.mark.parametrize("committed", [True, False])
def test_the_last_file_to_leave_a_folder_does_not_say_where_it_went(checkout: Path, committed: bool) -> None:
    _folder_checkout(checkout)
    _write(checkout, "docs/specs/c.json", "docs/specs/d.json")
    _commit(checkout, "more")
    _move(checkout, *((f"docs/specs/{name}", f"contracts/{name}") for name in ("a.json", "c.json", "d.json")))
    _move(checkout, ("docs/specs/api/b.json", "contracts/api/b.json"))
    subprocess.run(["git", "rm", "-q", "-f", "contracts/api/b.json"], cwd=checkout, check=True)
    _write(checkout, "docs/specs/z.json")
    _commit(checkout, "most")
    _move(checkout, ("docs/specs/z.json", "archive/z.json"))
    if committed:
        _commit(checkout, "straggler")
    assert [text for text in _fix_texts(_real_report(checkout)) if "renamed to" in str(text)] == []


def test_a_folder_that_left_an_older_file_elsewhere_is_still_followed(checkout: Path) -> None:
    _folder_checkout(checkout)
    _write(checkout, "docs/specs/old.json")
    _commit(checkout, "old")
    _move(checkout, ("docs/specs/old.json", "archive/old.json"))
    _commit(checkout, "archive one")
    _move(checkout, ("docs/specs", "specs"))
    sha = _commit(checkout, "move")
    assert _fix_texts(_real_report(checkout)) == [f"renamed to ../specs/ in {sha}; point the mention at ../specs/"]


def test_a_folder_moved_through_an_existing_one_is_followed_to_where_its_files_are(checkout: Path) -> None:
    _folder_checkout(checkout)
    _write(checkout, "lib/other.json")
    _commit(checkout, "lib")
    _move(checkout, ("docs/specs/a.json", "lib/a.json"), ("docs/specs/api/b.json", "lib/api/b.json"))
    _commit(checkout, "into lib")
    _move(checkout, ("lib/a.json", "contracts/a.json"), ("lib/api/b.json", "contracts/api/b.json"))
    sha = _commit(checkout, "on again")
    assert _fix_texts(_real_report(checkout)) == [
        f"renamed to ../contracts/ in {sha}; point the mention at ../contracts/"
    ]


def test_a_file_chain_does_not_end_at_a_folder_of_the_same_name(checkout: Path) -> None:
    _write(checkout, "bin/run")
    (checkout / "docs" / "a.md").write_text("Run [it](../bin/run).\n", encoding="utf-8")
    _commit(checkout, "run")
    _move(checkout, ("bin/run", "bin/cli"))
    _commit(checkout, "cli")
    _move(checkout, ("bin/cli", "bin/main"))
    _move(checkout, ("bin/main", "bin/cli/main"))
    sha = _commit(checkout, "package")
    assert _fix_texts(_real_report(checkout)) == [
        f"renamed to ../bin/cli/main in {sha}; point the mention at ../bin/cli/main"
    ]


def test_a_folder_emptied_into_its_parent_is_not_called_renamed(checkout: Path) -> None:
    _folder_checkout(checkout)
    _move(checkout, ("docs/specs/a.json", "docs/a.json"), ("docs/specs/api/b.json", "docs/api/b.json"))
    _commit(checkout, "flatten")
    assert [text for text in _fix_texts(_real_report(checkout)) if "renamed to" in str(text)] == []


@pytest.mark.parametrize("edited", [True, False])
def test_files_deleted_from_a_folder_before_count_against_the_last_one(checkout: Path, edited: bool) -> None:
    _write(checkout, *(f"docs/specs/{name}.json" for name in "abdez"))
    (checkout / "docs" / "a.md").write_text("See [specs](specs/).\n", encoding="utf-8")
    _commit(checkout, "specs")
    for name in "abde":
        subprocess.run(["git", "rm", "-q", f"docs/specs/{name}.json"], cwd=checkout, check=True)
        if edited:
            _write(checkout, f"contracts/{name}.yaml")
    _commit(checkout, "most")
    _move(checkout, ("docs/specs/z.json", "archive/z.json"))
    _commit(checkout, "straggler")
    assert [text for text in _fix_texts(_real_report(checkout)) if "renamed to" in str(text)] == []


def test_a_shallow_clone_names_no_folder_for_a_staged_move(checkout: Path, tmp_path: Path) -> None:
    _folder_checkout(checkout)
    shallow = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{checkout}", str(shallow)], check=True)
    _move(shallow, ("docs/specs", "specs"))
    assert [text for text in _fix_texts(_real_report(shallow)) if "renamed to" in str(text)] == []
