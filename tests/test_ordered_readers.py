"""The ordered readers of the command definition files: definition order, the
definition's own description, and what each marks private.
"""

from __future__ import annotations

import json
import tomllib

from stack_intel.definition_files import Target, Unreadable
from stack_intel.make_targets import ordered_targets, read_make_targets
from stack_intel.mise_tasks import mise_file_from_bytes, ordered_tasks
from stack_intel.package_manifest import ordered_scripts, package_manager_field

# ── Makefile ─────────────────────────────────────────────────────────────


def test_make_targets_keep_the_order_of_their_first_rule() -> None:
    text = "test:\n\tpytest\nlint: ## Run ruff\n\truff check\nbuild: lint test\n"
    assert [t.name for t in ordered_targets(text)] == ["test", "lint", "build"]


def test_a_make_description_is_the_text_after_two_hashes_on_the_rule_line() -> None:
    text = "lint: deps ## Run   ruff\nplain: # an ordinary comment\n\techo\nbare:\n"
    assert {t.name: t.description for t in ordered_targets(text)} == {"lint": "Run ruff", "plain": None, "bare": None}


def test_a_later_rule_gives_a_description_an_earlier_one_lacked_and_never_replaces_one() -> None:
    text = "a:\nb: ## first\na: x ## late\nb: y ## second\n"
    assert [(t.name, t.description) for t in ordered_targets(text)] == [("a", "late"), ("b", "first")]


def test_several_targets_on_one_rule_line_share_its_description_in_the_written_order() -> None:
    assert [(t.name, t.description) for t in ordered_targets("b a: ## both\n")] == [("b", "both"), ("a", "both")]


def test_underscore_and_dot_targets_are_private_and_special_targets_are_not_listed() -> None:
    text = ".PHONY: lint _hidden\n_hidden:\n\t:\n.cache:\n\t:\nlint:\n\t:\n.DEFAULT_GOAL := lint\n"
    assert [(t.name, t.private) for t in ordered_targets(text)] == [
        ("_hidden", True),
        (".cache", True),
        ("lint", False),
    ]


def test_a_goal_only_phony_names_is_not_listed_but_stays_in_the_target_set() -> None:
    read = read_make_targets(".PHONY: ghost\nreal:\n")
    assert "ghost" in read.targets
    assert [t.name for t in read.ordered] == ["real"]


def test_the_ordered_list_does_not_change_what_a_make_target_set_equals() -> None:
    assert read_make_targets("a:\nb:\n").targets == frozenset({"a", "b"})
    assert read_make_targets("a:\n") == read_make_targets("a: ## described\n")


def test_a_target_built_from_a_variable_is_listed_by_its_expansion() -> None:
    assert [t.name for t in ordered_targets("NAME = serve\n$(NAME):\n")] == ["serve"]


# ── mise ─────────────────────────────────────────────────────────────────


def test_mise_tasks_keep_file_order_with_description_and_hide() -> None:
    data = tomllib.loads(
        '[tasks.zeta]\ndescription = "Last   letter"\n\n[tasks.alpha]\nrun = "x"\n\n[tasks.secret]\nhide = true\n'
    )
    assert ordered_tasks(data) == [
        Target("zeta", "Last letter", False),
        Target("alpha", None, False),
        Target("secret", None, True),
    ]


def test_a_mise_task_given_as_a_string_has_no_description() -> None:
    assert ordered_tasks({"tasks": {"b": "echo b", "a": ["echo", "a"]}}) == [Target("b"), Target("a")]


def test_a_config_without_tasks_has_none_and_hide_must_be_true() -> None:
    assert ordered_tasks({}) == []
    assert ordered_tasks({"tasks": {"x": {"hide": "yes", "description": 3}}}) == [Target("x")]


def test_a_parsed_mise_config_carries_its_ordered_tasks_and_still_compares_by_its_names() -> None:
    read = mise_file_from_bytes("mise.toml", b'[tasks.b]\ndescription = "B"\n[tasks.a]\n')
    assert not isinstance(read, Unreadable)
    assert [t.name for t in read.ordered] == ["b", "a"]
    assert read.tasks == frozenset({"a", "b"})


# ── package.json ─────────────────────────────────────────────────────────


def test_package_scripts_keep_the_order_the_manifest_writes_them() -> None:
    data = json.dumps({"scripts": {"zz": "x", "build": "y", "dev": "z"}}).encode()
    assert ordered_scripts("package.json", data) == [Target("zz"), Target("build"), Target("dev")]


def test_a_manifest_without_scripts_lists_none_and_a_broken_one_is_unreadable() -> None:
    assert ordered_scripts("package.json", b'{"name": "x"}') == []
    assert ordered_scripts("package.json", b'{"scripts": []}') == []
    broken = ordered_scripts("web/package.json", b"{")
    assert isinstance(broken, Unreadable)
    assert broken.file == "web/package.json"


def test_the_package_manager_is_the_name_before_the_version() -> None:
    assert package_manager_field("package.json", b'{"packageManager": "bun@1.4.5"}') == "bun"
    assert package_manager_field("package.json", b'{"packageManager": "pnpm@10.1.0+sha512.abc"}') == "pnpm"
    assert package_manager_field("package.json", b'{"name": "x"}') is None
    assert package_manager_field("package.json", b'{"packageManager": 3}') is None
    assert isinstance(package_manager_field("package.json", b"["), Unreadable)
