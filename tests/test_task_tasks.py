"""Taskfiles as Task reads them: which tasks a file defines, and how a repository's Taskfiles and
their includes settle ``task NAME``.
"""

from __future__ import annotations

import textwrap
from collections.abc import Mapping

import pytest

from stack_intel.definition_files import Target, Unreadable
from stack_intel.task_tasks import (
    OVERRIDE_NAMES,
    TASKFILE_NAMES,
    TaskFile,
    TaskProject,
    Unsettled,
    is_task_file,
    ordered_tasks,
    task_file_from_bytes,
    tasks,
)


def _read(text: str) -> TaskFile:
    found = task_file_from_bytes("Taskfile.yml", textwrap.dedent(text).encode())
    assert isinstance(found, TaskFile)
    return found


def test_tasks_aliases_internal_and_desc() -> None:
    found = _read(
        """\
        version: '3'
        tasks:
          build: go build
          test:
            desc: Run the tests
            aliases: [t]
          lint:
            - echo lint
          secret:
            internal: true
            cmds: [echo]
        """
    )
    assert [(t.name, t.aliases, t.internal, t.description) for t in found.tasks] == [
        ("build", (), False, None),
        ("test", ("t",), False, "Run the tests"),
        ("lint", (), False, None),
        ("secret", (), True, None),
    ]
    data = textwrap.dedent("version: 3\ntasks:\n  build: x\n  test:\n    desc: Test\n    aliases: [t]\n").encode()
    assert tasks("Taskfile.yml", data) == {"build", "test", "t"}
    assert ordered_tasks("Taskfile.yml", data) == [Target("build"), Target("test", "Test")]


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        pytest.param("tasks:\n  a: x\n", "version none", id="no-version"),
        pytest.param("version: '2'\ntasks:\n  a: x\n", "version '2'", id="version-2"),
        pytest.param("version: 3.0\ntasks:\n  a: x\n", "version '3.0'", id="float-version"),
        pytest.param("version: 3\ntasks:\n  yes: x\n", "not a string", id="yes-key"),
        pytest.param("version: 3\ntasks:\n  on: x\n", "not a string", id="on-key"),
        pytest.param("version: 3\ntasks:\n  1: x\n", "not a string", id="number-key"),
        pytest.param("version: 3\ntasks:\n  a: x\n  a: y\n", "appears twice", id="duplicate-key"),
        pytest.param("version: 3\ntasks:\n  '{{.X}}': x\n", "templated task name", id="templated-key"),
        pytest.param("version: 3\ntasks:\n  a:\n    aliases: x\n", "not a list", id="alias-not-a-list"),
        pytest.param("version: 3\ntasks:\n  a:\n    aliases: [yes]\n", "not a string", id="alias-yes"),
        pytest.param("version: 3\ntasks:\n  a:\n    aliases: ['{{.X}}']\n", "templated alias", id="templated-alias"),
        pytest.param("version: 3\ntasks:\n  a:\n    internal: 'true'\n", "true or false", id="internal-string"),
        pytest.param("version: 3\nx: &a {b: 1}\ntasks:\n  <<: *a\n", "merge key", id="merge-key"),
        pytest.param("version: 3\nincludes:\n  x:\n    dir: d\n", "no taskfile", id="include-without-taskfile"),
        pytest.param("version: 3\nincludes:\n  x:\n    taskfile: a\n    checksum: c\n", "checksum", id="checksum"),
        pytest.param("version: 3\nincludes:\n  x:\n    taskfile: a\n    dir: '{{.D}}'\n", "templated dir", id="dir"),
        pytest.param("version: 3\nincludes:\n  '{{.N}}': a\n", "templated include", id="templated-namespace"),
        pytest.param("version: 3\n---\nversion: 3\n", "one YAML document", id="two-documents"),
        pytest.param("- a\n", "not a mapping", id="not-a-mapping"),
    ],
)
def test_what_task_reads_differently_or_rejects_makes_the_file_opaque(text: str, reason: str) -> None:
    found = _read(text)
    assert found.opaque is not None
    assert reason in found.opaque


def test_invalid_yaml_is_unreadable() -> None:
    assert isinstance(task_file_from_bytes("Taskfile.yml", b"version: [3\n"), Unreadable)


def test_includes_as_a_string_or_a_mapping() -> None:
    found = _read(
        """\
        version: '3'
        includes:
          docs: ./docs
          tools:
            taskfile: ./tools/Taskfile.yml
            dir: ./tools
            optional: false
            internal: true
            flatten: false
            aliases: [t]
            excludes: [secret, 'ns:*']
            vars: {X: 1}
        """
    )
    assert [(i.namespace, i.taskfile, i.internal, i.aliases, i.excludes) for i in found.includes] == [
        ("docs", "./docs", False, (), ()),
        ("tools", "./tools/Taskfile.yml", True, ("t",), ("secret", "ns:*")),
    ]


def test_task_files() -> None:
    assert all(
        is_task_file(p) for p in ("Taskfile.yml", "a/taskfile.dist.yaml", "Taskfile.override.yml", ".taskrc.yml")
    )
    assert not any(is_task_file(p) for p in ("tasks.yml", "Taskfile.json"))


def _project(files: Mapping[str, str], *, untracked: frozenset[str] = frozenset()) -> TaskProject:
    texts = {rel: textwrap.dedent(text).encode() for rel, text in files.items()}
    dirs: set[str] = set()
    for rel in texts:
        directory = rel
        while "/" in directory:
            directory = directory.rsplit("/", 1)[0]
            dirs.add(directory)
    return TaskProject(texts, frozenset(texts) - untracked, dirs, lambda rel: task_file_from_bytes(rel, texts[rel]))


ROOT = """\
    version: '3'
    includes:
      tools:
        taskfile: ./tools
        aliases: [t]
        excludes: [secret]
      flat:
        taskfile: ./flat/Taskfile.yml
        flatten: true
    tasks:
      build:
        aliases: [b]
        cmds: [echo]
      gen-*: echo
      private:
        internal: true
        cmds: [echo]
    """
REPO = {
    "Taskfile.yml": ROOT,
    "tools/Taskfile.yml": "version: 3\nincludes:\n  sub: ./sub\ntasks:\n  default: x\n  fmt: x\n  secret: x\n",
    "tools/sub/taskfile.yml": "version: 3\ntasks:\n  deep: x\n",
    "flat/Taskfile.yml": "version: 3\ntasks:\n  flatty: x\n",
}


@pytest.mark.parametrize(
    ("name", "outcome"),
    [
        ("build", "ok"),
        ("b", "ok"),
        ("gen-docs", "ok"),
        ("gen-a:b", "ok"),
        ("tools", "ok"),
        ("t", "ok"),
        ("tools:fmt", "ok"),
        ("t:fmt", "ok"),
        ("tools:default", "ok"),
        ("tools:sub:deep", "ok"),
        ("t:sub:deep", "ok"),
        ("flatty", "ok"),
        ("private", "internal"),
        ("tools:secret", "unknown"),
        ("nope", "fail"),
        ("tools:nope", "fail"),
        ("flat:flatty", "fail"),
        ("sub:deep", "fail"),
    ],
)
def test_a_name_is_looked_up_as_task_looks_it_up(name: str, outcome: str) -> None:
    assert _project(REPO).lookup("", name).outcome == outcome


def test_the_missing_detail_names_the_taskfile() -> None:
    assert _project(REPO).lookup("", "nope").detail == "no task 'nope' in Taskfile.yml"


def test_a_name_task_before_3_55_reads_as_a_pattern_is_unknown() -> None:
    project = _project({"Taskfile.yml": "version: 3\ntasks:\n  a.b: x\n"})
    assert project.lookup("", "aXb").outcome == "unknown"


def test_two_tasks_with_one_alias_are_unknown() -> None:
    project = _project({"Taskfile.yml": "version: 3\ntasks:\n  a:\n    aliases: [x]\n  b:\n    aliases: [x]\n"})
    assert project.lookup("", "x").outcome == "unknown"


def test_the_first_taskfile_at_or_above_the_directory_is_read() -> None:
    project = _project(
        {"Taskfile.yml": "version: 3\ntasks:\n  a: x\n", "web/taskfile.yaml": "version: 3\ntasks:\n  b: x\n"}
    )
    assert project.taskfile("web") == "web/taskfile.yaml"
    assert project.taskfile("docs") == "Taskfile.yml"
    assert project.lookup("web", "a").outcome == "fail"
    names = (*TASKFILE_NAMES, *OVERRIDE_NAMES, ".taskrc.yml", ".taskrc.yaml")
    assert project.candidates("web", "web/taskfile.yaml") == [f"web/{n}" for n in names if n != "taskfile.yaml"]
    assert project.taskfile("") == "Taskfile.yml"
    assert _project({"web/Taskfile.yml": "version: 3\n"}).taskfile("") is None


@pytest.mark.os_dependent
@pytest.mark.parametrize(
    ("files", "reason"),
    [
        pytest.param({"TASKFILE.YML": "version: 3\n"}, "case-insensitive", id="case-variant"),
        pytest.param(
            {"Taskfile.yml": "version: 3\n", "Taskfile.override.yml": "version: 3\n"}, "overrides", id="override"
        ),
        pytest.param({"Taskfile.yml": "version: 3\n", ".taskrc.yml": "verbose: true\n"}, "configures", id="taskrc"),
    ],
)
def test_what_changes_which_taskfile_task_reads_is_unsettled(files: Mapping[str, str], reason: str) -> None:
    with pytest.raises(Unsettled, match=reason):
        _project(files).taskfile("")


def test_an_untracked_taskfile_is_unsettled() -> None:
    project = _project({"Taskfile.yml": "version: 3\n"}, untracked=frozenset({"Taskfile.yml"}))
    with pytest.raises(Unsettled, match="not tracked"):
        project.taskfile("")


@pytest.mark.parametrize(
    ("include", "reason"),
    [
        pytest.param("'{{.DIR}}/Taskfile.yml'", "does not follow", id="templated"),
        pytest.param("https://example.com/Taskfile.yml", "does not follow", id="url"),
        pytest.param("git::https://example.com/repo.git//Taskfile.yml", "does not follow", id="git"),
        pytest.param("$HOME/Taskfile.yml", "does not follow", id="variable"),
        pytest.param("~/Taskfile.yml", "does not follow", id="home"),
        pytest.param("/etc/Taskfile.yml", "does not follow", id="absolute"),
        pytest.param("../Taskfile.yml", "leaves the repository", id="leaving"),
        pytest.param("./absent.yml", "does not track", id="absent"),
        pytest.param("{taskfile: ./absent.yml, optional: true}", "does not track", id="absent-optional"),
        pytest.param("./empty", "without a Taskfile", id="directory-without-a-taskfile"),
    ],
)
def test_an_include_the_reader_cannot_follow_is_unsettled(include: str, reason: str) -> None:
    project = _project({"Taskfile.yml": f"version: 3\nincludes:\n  x: {include}\n", "empty/README.md": ""})
    with pytest.raises(Unsettled, match=reason):
        project.lookup("", "a")


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        pytest.param(
            {
                "Taskfile.yml": "version: 3\nincludes:\n  a: a.yml\n",
                "a.yml": "version: 3\nincludes:\n  b: Taskfile.yml\n",
            },
            "includes itself",
            id="cycle",
        ),
        pytest.param(
            {
                "Taskfile.yml": "version: 3\nincludes:\n  a: {taskfile: a.yml, flatten: true}\ntasks:\n  x: y\n",
                "a.yml": "version: 3\ntasks:\n  x: y\n",
            },
            "defined twice",
            id="flatten-conflict",
        ),
        pytest.param(
            {"Taskfile.yml": "version: 3\nincludes:\n  a: a.yml\n", "a.yml": "version: 3\ndotenv: ['.env']\n"},
            "dotenv",
            id="included-dotenv",
        ),
        pytest.param(
            {"Taskfile.yml": "version: 3\nincludes:\n  a: a.yml\n", "a.yml": "version: 2\n"}, "version", id="v2"
        ),
    ],
)
def test_what_task_rejects_across_includes_is_unsettled(files: Mapping[str, str], reason: str) -> None:
    with pytest.raises(Unsettled, match=reason):
        _project(files).lookup("", "x")


def test_an_excluded_name_that_another_include_defines_is_the_other() -> None:
    project = _project(
        {
            "Taskfile.yml": "version: 3\nincludes:\n  a: {taskfile: a.yml, flatten: true, excludes: [x]}\n"
            "  b: {taskfile: b.yml, flatten: true}\n",
            "a.yml": "version: 3\ntasks:\n  x: y\n",
            "b.yml": "version: 3\ntasks:\n  x: y\n",
        }
    )
    found = project.lookup("", "x")
    assert (found.outcome, found.file) == ("ok", "b.yml")


_ODD_SCALARS = (
    "2024-02-30",
    "2024-13-01T25:61:61Z",
    "0x_",
    "0b_",
    "0o_",
    "1_",
    "_1",
    "1:2:3:x",
    "9" * 5000,
    "-.inf",
    ".nan",
    "1e9999",
    "!!timestamp nope",
    "!!int x",
    "!!float x",
    "!!bool maybe",
    "!!binary '***'",
    "!!python/name:os.system",
    "!custom 3",
    "~",
    "yes",
    "'3'",
    "&a 3",
    "*a",
    "[1, 2]",
    "{a: 1}",
    '"\\x"',
)
_SLOTS = (
    "version: {v}\ntasks:\n  a: echo\n",
    "version: '3'\ntasks:\n  a:\n    desc: {v}\n",
    "version: '3'\ntasks:\n  {v}: echo\n",
    "version: '3'\ntasks:\n  a:\n    aliases: [{v}]\n",
    "version: '3'\ntasks:\n  a:\n    internal: {v}\n",
    "version: '3'\nincludes:\n  {v}: ./x\n",
    "version: '3'\nincludes:\n  a:\n    taskfile: {v}\n    optional: {v}\n",
    "version: '3'\ntasks: {v}\n",
    "{v}: '3'\n",
)


@pytest.mark.parametrize("slot", _SLOTS)
def test_no_scalar_stops_the_reader(slot: str) -> None:
    for value in _ODD_SCALARS:
        data = slot.replace("{v}", value).encode()
        for cut in (data, data[: len(data) // 2], data.replace(b"\n", b"\r")):
            found = task_file_from_bytes("Taskfile.yml", cut)
            assert isinstance(found, TaskFile | Unreadable), (slot, value)


def test_an_invalid_timestamp_in_a_description_is_read_as_text() -> None:
    found = _read("""\
        version: '3'
        tasks:
          a:
            desc: 2024-02-30
        """)
    assert found.opaque is None
    assert found.tasks[0].description == "2024-02-30"


def test_a_huge_version_number_is_opaque_not_a_crash() -> None:
    found = task_file_from_bytes("Taskfile.yml", b"version: " + b"9" * 5000 + b"\ntasks:\n  a: echo\n")
    assert isinstance(found, TaskFile)
    assert found.opaque is not None
    assert "version" in found.opaque


def test_random_bytes_never_stop_the_reader() -> None:
    import random

    rng = random.Random(7)
    seed = b"version: '3'\nincludes:\n  db: ./db\ntasks:\n  a:\n    desc: 2024-01-01\n    aliases: [b, c]\n"
    alphabet = b" :-'\"!&*[]{}#|>\n\t0123456789abcxyz_.~\\%@`"
    for _ in range(3000):
        data = bytearray(seed)
        for _ in range(rng.randint(1, 6)):
            data[rng.randrange(len(data))] = rng.choice(alphabet)
        found = task_file_from_bytes("Taskfile.yml", bytes(data))
        assert isinstance(found, TaskFile | Unreadable), bytes(data)
