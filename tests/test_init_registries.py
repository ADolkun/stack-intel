"""``init``'s ``[[registries]]``: the Protocols whose implementers are told apart by a name string."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

import pytest
from init_repos import flat, scratch_repo
from test_init import config_of, init, isolated

from stack_intel import cli
from stack_intel.config import CONFIG_REL, RegistryConfig, parse_config

__all__ = ["isolated"]

JUICERS = "services/press/press/juicers"
MONOREPO = {
    "services/press/press/__init__.py": "",
    f"{JUICERS}/__init__.py": "",
    f"{JUICERS}/contract.py": (
        "from typing import Protocol\n\n\n"
        "class Juicer(Protocol):\n"
        "    @property\n    def label(self) -> str: ...\n\n"
        "    def squeeze(self, fruit: bytes) -> str: ...\n"
    ),
    f"{JUICERS}/kinds.py": "".join(
        f'class {name}Juicer:\n    label = "{name.lower()}"\n\n'
        "    def squeeze(self, fruit: bytes) -> str:\n        return ''\n\n\n"
        for name in ("Apple", "Pear", "Quince")
    ),
    "services/orchard/orchard/__init__.py": "",
    "services/orchard/orchard/checks.py": (
        "from typing import Protocol\n\n\n"
        "class OrchardCheck(Protocol):\n"
        "    check_code: str\n\n"
        "    def passes(self) -> bool: ...\n\n\n"
        "class FrostWatch:\n"
        '    check_code = "OC-FROST"\n\n'
        "    def passes(self) -> bool:\n        return True\n\n\n"
        "class SoilDamp:\n"
        "    @property\n    def check_code(self) -> str:\n        return 'OC-SOIL'\n\n"
        "    def passes(self) -> bool:\n        return True\n\n\n"
        "class BeeVisits:\n"
        "    @property\n    def check_code(self) -> str:\n        return 'OC-BEES'\n\n"
        "    def passes(self) -> bool:\n        return True\n"
    ),
}
ENTRIES = (
    RegistryConfig("orchard-check", "protocol", "OrchardCheck", "check_code"),
    RegistryConfig("juicer", "protocol", "Juicer", "label"),
)


def registries_of(repo: Path) -> tuple[RegistryConfig, ...]:
    if not (repo / CONFIG_REL).exists():
        return ()
    return parse_config(config_of(repo)).registries


def looked_up(repo: Path, key: str, capsys: pytest.CaptureFixture[str]) -> str:
    capsys.readouterr()
    assert cli.main(["registry-lookup", "--key", key, "--repo-root", str(repo)]) == 0
    return capsys.readouterr().out


def test_a_monorepo_gets_an_entry_for_each_protocol_told_apart_by_a_name(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = scratch_repo(isolated / "r", MONOREPO)
    assert init(repo, "--yes") == 0
    out = capsys.readouterr().out
    assert registries_of(repo) == ENTRIES
    assert "registries orchard-check (OrchardCheck by check_code), juicer (Juicer by label)" in flat(out)
    assert "cannot prove" not in out
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    for key, provider in (("pear", "PearJuicer"), ("OC-SOIL", "SoilDamp"), ("OC-FROST", "FrostWatch")):
        assert provider in looked_up(repo, key, capsys)


def _implementer(name: str, body: str) -> str:
    return f"class {name}:\n{body}\n    def fire(self) -> None:\n        pass\n\n\n"


def _bells(member: str, bodies: tuple[str, str], *, before: str = "") -> str:
    first, second = bodies
    return (
        f"from typing import ClassVar, Protocol\n\n\n{before}"
        f"class Bell(Protocol):\n    {member}\n\n    def fire(self) -> None: ...\n\n\n"
        + _implementer("Gong", first)
        + _implementer("Chime", second)
    )


def _values(form: str) -> tuple[str, str]:
    return form.format("gong"), form.format("chime")


ATTRIBUTE = "name: str"
PROPERTY = "@property\n    def name(self) -> str: ..."
FORMS = {
    "class-attribute": _bells(ATTRIBUTE, _values('    name = "{}"\n')),
    "annotated": _bells(ATTRIBUTE, _values('    name: str = "{}"\n')),
    "classvar": _bells("name: ClassVar[str]", _values('    name: ClassVar[str] = "{}"\n')),
    "property": _bells(PROPERTY, _values('    @property\n    def name(self) -> str:\n        return "{}"\n')),
    "set-in-init": _bells(ATTRIBUTE, _values('    def __init__(self) -> None:\n        self.name = "{}"\n')),
    "module-constant": _bells(
        ATTRIBUTE, ("    name: str = GONG\n", "    name: str = CHIME\n"), before='GONG = "g"\nCHIME = "c"\n'
    ),
    "init-argument": _bells(ATTRIBUTE, ("    def __init__(self, name: str) -> None:\n        self.name = name\n",) * 2)
    + 'ALL = [Gong("gong"), Chime("chime")]\n',
    "inherited": _bells(ATTRIBUTE, ('    name: str = "gong"\n',) * 2).replace(
        'class Chime:\n    name: str = "gong"\n', 'class Chime(Gong):\n    name: str = "chime"\n'
    ),
    "explicit": _bells(ATTRIBUTE, _values('    name = "{}"\n')).replace("Gong:", "Gong(Bell):"),
    "dotted-protocol": _bells(ATTRIBUTE, _values('    name = "{}"\n'))
    .replace("Protocol\n\n\n", "Protocol\nimport typing\n\n\n")
    .replace("Bell(Protocol)", "Bell(\n    typing.Protocol,\n)"),
}
BELL = (RegistryConfig("bell", "protocol", "Bell", "name"),)
OTHER_CONFIG = "[agents]\n"
BLOCK = '[[registries]] name = "bell" protocol = "Bell" key = "name"'


@pytest.mark.parametrize("place", ["new-config", "dry-run", "kept-config"])
@pytest.mark.parametrize("form", FORMS)
def test_each_way_to_write_a_name_is_read_wherever_init_says_it(
    isolated: Path, capsys: pytest.CaptureFixture[str], form: str, place: str
) -> None:
    kept = {CONFIG_REL: OTHER_CONFIG} if place == "kept-config" else {}
    repo = scratch_repo(isolated / "r", {"app/bells.py": FORMS[form], **kept})
    assert init(repo, "--dry-run" if place == "dry-run" else "--yes") == 0
    out = flat(capsys.readouterr().out)
    assert "bell (Bell by name)" in out
    if place == "new-config":
        assert registries_of(repo) == BELL
        assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
        key = "g" if form == "module-constant" else "gong"
        assert "Gong" in looked_up(repo, key, capsys)
    elif place == "kept-config":
        assert f"To use it, add: {BLOCK}" in out
        assert config_of(repo) == OTHER_CONFIG
    else:
        assert not (repo / CONFIG_REL).exists()


def test_a_config_with_registries_is_offered_nothing_more(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    kept = '[[registries]]\nname = "mine"\nprotocol = "OrchardCheck"\nkey = "check_code"\n'
    repo = scratch_repo(isolated / "r", {**MONOREPO, CONFIG_REL: kept})
    assert init(repo, "--yes") == 0
    out = flat(capsys.readouterr().out)
    assert "registries mine (OrchardCheck by check_code)" in out
    assert "juicer" not in out
    assert registries_of(repo) == (RegistryConfig("mine", "protocol", "OrchardCheck", "check_code"),)


PLAIN = _bells(ATTRIBUTE, _values('    name = "{}"\n'))
# Another Protocol of the same name, which no class of PLAIN implements.
PIPES = (
    PLAIN.replace("Gong", "Flute")
    .replace('"gong"', '"flute"')
    .replace("Chime", "Harp")
    .replace('"chime"', '"harp"')
    .replace("fire", "blow")
)
NOTHING = {
    "a-test-file": {"app/test_bells.py": PLAIN},
    "a-test-folder": {"tests/bells.py": PLAIN},
    "an-example": {"examples/bells.py": PLAIN},
    "vendored": {"vendor/bells.py": PLAIN},
    "vendored-private": {"app/_vendor/bells.py": PLAIN},
    "a-dot-folder": {".claude/bells.py": PLAIN},
    "one-implementer": {"app/bells.py": PLAIN.split("class Chime")[0]},
    "implementers-in-tests": {
        "app/bells.py": PLAIN.split("class Chime")[0],
        "tests/fakes.py": _implementer("Fake", '    name = "fake"\n'),
    },
    "a-shared-value": {"app/bells.py": PLAIN.replace('"chime"', '"gong"')},
    "a-sentence": {"app/bells.py": PLAIN.replace('"chime"', '"Rings twice"')},
    "an-empty-string": {"app/bells.py": PLAIN.replace('"chime"', '""')},
    "computed": {"app/bells.py": PLAIN.replace('"chime"', 'make("chime")')},
    "f-strings": {"app/bells.py": PLAIN.replace('"gong"', 'f"g-{id(0)}"').replace('"chime"', 'f"c-{id(0)}"')},
    # The matcher reads no type for these, so whether the class implements the Protocol is not proven.
    "a-constant-without-annotation": {
        "app/bells.py": 'CHIME = "chime"\n' + PLAIN.replace('name = "chime"', "name = CHIME")
    },
    "not-a-protocol": {"app/bells.py": PLAIN.replace("Bell(Protocol)", "Bell")},
    "not-a-string": {"app/bells.py": PLAIN.replace("name: str", "name: object")},
    "not-named-like-a-name": {"app/bells.py": PLAIN.replace("name", "greeting")},
    "a-method": {"app/bells.py": _bells("def name(self) -> str: ...", _values('    name = "{}"\n'))},
    # A Protocol of its key alone is met by every class that happens to hold such a member.
    "only-the-key": {"app/bells.py": PLAIN.replace("\n\n    def fire(self) -> None: ...", "")},
}


@pytest.mark.parametrize("files", NOTHING.values(), ids=NOTHING)
def test_no_entry_where_it_is_not_proven(isolated: Path, files: Mapping[str, str]) -> None:
    repo = scratch_repo(isolated / "r", {"README.md": "# Bells\n", **files})
    assert init(repo, "--yes") == 0
    assert registries_of(repo) == ()


def test_a_class_that_holds_the_name_as_a_property_is_counted_among_them(isolated: Path) -> None:
    text = PLAIN.replace('    name = "chime"\n', '    @property\n    def name(self) -> str:\n        return "chime"\n')
    repo = scratch_repo(isolated / "r", {"app/bells.py": text})
    assert init(repo, "--yes") == 0
    assert registries_of(repo) == BELL


def test_a_key_that_cannot_be_read_keeps_the_entry_and_is_counted(
    isolated: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = PLAIN + _implementer("Siren", "    name = make()\n")
    repo = scratch_repo(isolated / "r", {"app/bells.py": text})
    assert init(repo, "--yes") == 0
    out = flat(capsys.readouterr().out)
    assert registries_of(repo) == BELL
    assert "bell: proposed for the 2 classes whose name is read; registry_lookup also lists 1 binding" in out
    assert "Siren" in looked_up(repo, "gong", capsys)


def test_two_protocols_of_one_name_are_told_apart_by_their_modules(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "r",
        {
            "brass/__init__.py": "",
            "brass/bells.py": PLAIN,
            "glass/__init__.py": "",
            "glass/bells.py": PIPES,
        },
    )
    assert init(repo, "--yes") == 0
    assert {(r.name, r.target) for r in registries_of(repo)} == {
        ("brass-bells-bell", "brass.bells:Bell"),
        ("glass-bells-bell", "glass.bells:Bell"),
    }
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0


def test_the_member_that_reads_most_like_a_name_is_the_key(isolated: Path) -> None:
    text = PLAIN.replace("name: str", "name: str\n    kind: str").replace(
        '    name = "gong"\n', '    name = "gong"\n    kind = "metal"\n'
    )
    text = text.replace('    name = "chime"\n', '    name = "chime"\n    kind = "wood"\n')
    repo = scratch_repo(isolated / "r", {"app/bells.py": text})
    assert init(repo, "--yes") == 0
    assert registries_of(repo) == BELL


def test_two_members_that_serve_alike_are_left_to_a_person(isolated: Path, capsys: pytest.CaptureFixture[str]) -> None:
    text = PLAIN.replace("name: str", "site_name: str\n    host_name: str")
    for value in ("gong", "chime"):
        text = text.replace(f'    name = "{value}"\n', f'    site_name = "{value}"\n    host_name = "{value}-host"\n')
    repo = scratch_repo(isolated / "r", {"app/bells.py": text})
    assert init(repo, "--yes") == 0
    assert registries_of(repo) == ()
    assert "Bell (app/bells.py:4): host_name and site_name would each serve as its key" in flat(capsys.readouterr().out)


def test_a_protocol_that_only_narrows_another_adds_no_second_entry(isolated: Path) -> None:
    text = PLAIN.replace("class Gong:", "class Loud(Bell, Protocol):\n    def fire(self) -> None: ...\n\n\nclass Gong:")
    repo = scratch_repo(isolated / "r", {"app/bells.py": text})
    assert init(repo, "--yes") == 0
    assert registries_of(repo) == BELL


def test_a_protocol_under_a_folder_no_config_can_name_is_left_out(isolated: Path) -> None:
    repo = scratch_repo(
        isolated / "r",
        {
            "brass/__init__.py": "",
            "brass/bells.py": PLAIN,
            "my-bells/__init__.py": "",
            "my-bells/bells.py": PIPES,
        },
    )
    assert init(repo, "--yes") == 0
    assert [r.target for r in registries_of(repo)] == ["brass.bells:Bell"]
    assert cli.main(["config-check", "--repo-root", str(repo)]) == 0


def test_a_protocol_that_only_resembles_another_keeps_its_own_entry(isolated: Path) -> None:
    loud = (
        "class Loud(Protocol):\n    name: str\n\n"
        "    def fire(self) -> None: ...\n\n    def boom(self) -> None: ...\n\n\n"
    )
    horns = "".join(
        _implementer(name, f'    name = "{name.lower()}"\n\n    def boom(self) -> None:\n        pass\n')
        for name in ("Horn", "Siren")
    )
    repo = scratch_repo(isolated / "r", {"app/bells.py": PLAIN + loud + horns})
    assert init(repo, "--yes") == 0
    assert [(r.name, r.target) for r in registries_of(repo)] == [("bell", "Bell"), ("loud", "Loud")]


def test_a_protocol_of_its_key_alone_needs_a_class_that_names_it(isolated: Path) -> None:
    text = PLAIN.replace("\n\n    def fire(self) -> None: ...", "").replace("class Gong:", "class Gong(Bell):")
    repo = scratch_repo(isolated / "r", {"app/bells.py": text})
    assert init(repo, "--yes") == 0
    assert registries_of(repo) == BELL


def _protocols(*names: str) -> str:
    return "from typing import Protocol\n\n\n" + "".join(
        f"class {name}(Protocol):\n    name: str\n\n    def fire(self) -> None: ...\n\n\n" for name in names
    )


BELLS = _implementer("Gong", '    name = "gong"\n') + _implementer("Chime", '    name = "chime"\n')
NESTED = "from typing import Protocol\n\n\n" + "".join(
    f"class {outer}:\n    class Spec(Protocol):\n        name: str\n\n        def fire(self) -> None: ...\n\n\n"
    for outer in ("Brass", "Glass")
)
ONE_NAME = {
    "private-and-public": ({"app/bells.py": _protocols("Bell", "_Bell") + BELLS}, ["bell", "bell-2"]),
    "nested": ({"app/bells.py": NESTED + BELLS}, ["brass-spec", "glass-spec"]),
    "cased-apart": ({"app/bells.py": _protocols("SQLStep", "SqlStep") + BELLS}, ["sql-step", "sql-step-2"]),
    "modules-named-alike": (
        {"press/__init__.py": "", "press/_bells.py": PIPES, "press/bells.py": PLAIN},
        ["bell", "bell-2"],
    ),
}


@pytest.mark.parametrize("place", ["new-config", "kept-config"])
@pytest.mark.parametrize(("files", "names"), ONE_NAME.values(), ids=ONE_NAME)
def test_protocols_whose_names_read_alike_get_entries_of_their_own(
    isolated: Path, capsys: pytest.CaptureFixture[str], files: Mapping[str, str], names: list[str], place: str
) -> None:
    kept = {CONFIG_REL: OTHER_CONFIG} if place == "kept-config" else {}
    repo = scratch_repo(isolated / "r", {**files, **kept})
    assert init(repo, "--yes") == 0
    out = flat(capsys.readouterr().out)
    if place == "new-config":
        assert sorted(r.name for r in registries_of(repo)) == names
        assert cli.main(["config-check", "--repo-root", str(repo)]) == 0
    else:
        assert sorted(re.findall(r'\[\[registries\]\] name = "([^"]+)"', out)) == names


@pytest.mark.parametrize("place", ["new-config", "kept-config"])
@pytest.mark.parametrize("unread", [20, 21])
def test_an_entry_whose_bindings_are_mostly_unread_is_left_out(
    isolated: Path, capsys: pytest.CaptureFixture[str], unread: int, place: str
) -> None:
    text = PLAIN + "".join(_implementer(f"Siren{number}", "    name = make()\n") for number in range(unread))
    kept = {CONFIG_REL: OTHER_CONFIG} if place == "kept-config" else {}
    repo = scratch_repo(isolated / "r", {"app/bells.py": text, **kept})
    assert init(repo, "--yes") == 0
    out = flat(capsys.readouterr().out)
    note = f"Bell (app/bells.py:4): name is read for 2 classes and {unread} bindings are not proven"
    if unread > 20:
        assert note in out
        assert "bell (Bell by name)" not in out
        assert registries_of(repo) == ()
    else:
        assert note not in out
        assert "bell (Bell by name)" in out
