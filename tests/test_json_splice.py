"""JSON edited as text: the addition lands with its siblings' layout and every other byte stays."""

from __future__ import annotations

import json

import pytest

from stack_intel import json_splice

ENTRY = {"command": "sh", "args": ["-c", "x"]}


def test_a_member_into_an_empty_object_opens_it_onto_lines() -> None:
    assert json_splice.add("{}\n", (), "s", ENTRY) == (
        '{\n  "s": {\n    "command": "sh",\n    "args": [\n      "-c",\n      "x"\n    ]\n  }\n}\n'
    )


def test_a_member_into_a_one_line_object_stays_on_its_line() -> None:
    text = '{"a": 1.50, "b": [1, 2]}\n'
    assert json_splice.add(text, (), "s", ENTRY) == (
        '{"a": 1.50, "b": [1, 2], "s": {"command": "sh", "args": ["-c", "x"]}}\n'
    )
    assert json_splice.add('{"servers": {}}', ("servers",), "s", 1) == '{"servers": {"s": 1}}'


def test_a_member_into_a_multi_line_object_takes_the_last_siblings_indent() -> None:
    text = '{\n  "a": {"keep": [1,2]},\n  "n": 1.50\n}\n'
    new = json_splice.add(text, (), "s", {"k": 1})
    assert new == '{\n  "a": {"keep": [1,2]},\n  "n": 1.50,\n  "s": {\n    "k": 1\n  }\n}\n'


def test_an_item_onto_an_array() -> None:
    text = '{\n  "hooks": {\n    "Stop": [\n      {"hooks": []}\n    ]\n  }\n}\n'
    new = json_splice.append(text, ("hooks", "Stop"), {"x": 1})
    assert (
        new == '{\n  "hooks": {\n    "Stop": [\n      {"hooks": []},\n      {\n        "x": 1\n      }\n    ]\n  }\n}\n'
    )
    assert json_splice.append('{"a": [1, 2]}', ("a",), 3) == '{"a": [1, 2, 3]}'


def test_missing_parents_are_added() -> None:
    text = '{\n  "permissions": {"allow": []}\n}\n'
    new = json_splice.append(text, ("hooks", "Stop"), 1)
    assert new == '{\n  "permissions": {"allow": []},\n  "hooks": {\n    "Stop": [\n      1\n    ]\n  }\n}\n'
    new = json_splice.append('{\n  "hooks": {}\n}\n', ("hooks", "Stop"), 1)
    assert new == '{\n  "hooks": {\n    "Stop": [\n      1\n    ]\n  }\n}\n'


@pytest.mark.parametrize("step", ["\t", "    "])
def test_the_files_indent_step_is_kept(step: str) -> None:
    text = f'{{\n{step}"mcpServers": {{\n{step}{step}"x": {{"command": "y"}}\n{step}}}\n}}\n'
    new = json_splice.add(text, ("mcpServers",), "s", {"k": [1]})
    added = f',\n{step * 2}"s": {{\n{step * 3}"k": [\n{step * 4}1\n{step * 3}]\n{step * 2}}}\n{step}}}\n}}\n'
    assert new == text[: text.index('"y"}') + 4] + added


def test_inline_arrays_and_number_spellings_are_kept_byte_for_byte() -> None:
    text = '{\n  "n": 1.50,\n  "e": 1E+2,\n  "list": [1,2,  3],\n  "u": "\\u00e9"\n}\n'
    new = json_splice.add(text, (), "s", True)
    assert new == text[: text.rindex("\n}")] + ',\n  "s": true\n}\n'


def test_a_byte_order_mark_and_crlf_are_kept() -> None:
    new = json_splice.add('\ufeff{\r\n  "a": 1\r\n}\r\n', (), "k", {"z": 1})
    assert new == '\ufeff{\r\n  "a": 1,\r\n  "k": {\r\n    "z": 1\r\n  }\r\n}\r\n'


def test_a_value_is_replaced_in_place() -> None:
    text = '{\n  "a": {"x": 1},\n  "b": 2.0\n}\n'
    assert json_splice.replace(text, ("a",), {"y": 2}) == '{\n  "a": {\n    "y": 2\n  },\n  "b": 2.0\n}\n'
    assert json_splice.replace('{"h": [1, {"x": 1}]}', ("h", 1), 5) == '{"h": [1, 5]}'


@pytest.mark.parametrize(
    "text",
    ['{\n  // mine\n  "a": 1\n}\n', '{\n  "a": 1,\n}\n', '{"a": [1, 2,]}', "not json"],
    ids=["comment", "trailing-comma-object", "trailing-comma-array", "not-json"],
)
def test_text_that_is_not_plain_json_is_refused_with_the_entry_to_add(text: str) -> None:
    with pytest.raises(json_splice.Refused) as refused:
        json_splice.add(text, ("mcpServers",), "s", {"command": "sh"})
    message = str(refused.value)
    assert message.startswith("it is not plain JSON (")
    assert message.endswith('add "s": {\n  "command": "sh"\n} to mcpServers by hand')


def test_an_edit_that_does_not_read_back_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The check after the splice: a text that parses, but not as the old data plus the addition."""
    monkeypatch.setattr(json_splice, "_insert", lambda doc, container, key, value: '{"a": 1, "s": 2}')
    with pytest.raises(json_splice.Refused, match="would not read back"):
        json_splice.add('{"a": 1}', (), "s", 1)


def test_a_member_that_is_there_or_a_parent_that_is_not_an_object_is_refused() -> None:
    with pytest.raises(json_splice.Refused, match=r"mcpServers\.s is there already"):
        json_splice.add('{"mcpServers": {"s": 1}}', ("mcpServers",), "s", 2)
    with pytest.raises(json_splice.Refused, match="hooks is not an object"):
        json_splice.append('{"hooks": []}', ("hooks", "Stop"), 1)
    with pytest.raises(json_splice.Refused, match=r"hooks\.Stop is not an array"):
        json_splice.append('{"hooks": {"Stop": {}}}', ("hooks", "Stop"), 1)


def test_a_repeated_key_is_edited_where_json_reads_it() -> None:
    text = '{"a": {"x": 1}, "a": {"y": 2}}'
    new = json_splice.add(text, ("a",), "z", 3)
    assert new == '{"a": {"x": 1}, "a": {"y": 2, "z": 3}}'
    assert json.loads(new) == {"a": {"y": 2, "z": 3}}


def test_at_reads_a_value() -> None:
    assert json_splice.at('{"a": [1, {"b": 2}]}', ("a", 1, "b")) == 2
    assert json_splice.at('{"a": 1}', ("b",)) is None
    assert json_splice.at("// no", ()) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{\n  "a": 1.50,\n  "s": {"x": 1},\n  "b": 2\n}\n', '{\n  "a": 1.50,\n  "b": 2\n}\n'),
        ('{\n  "a": 1.50,\n  "s": {\n    "x": 1\n  }\n}\n', '{\n  "a": 1.50\n}\n'),
        ('{\n  "s": 1,\n  "a": 1.50\n}\n', '{\n  "a": 1.50\n}\n'),
        ('{"s": 1}', "{}"),
        ('\ufeff{"a": [1, 2], "s": 1}\r\n', '\ufeff{"a": [1, 2]}\r\n'),
    ],
    ids=["middle", "last", "first", "only", "bom-crlf"],
)
def test_a_member_is_removed_with_its_separator_and_every_other_byte_stays(text: str, expected: str) -> None:
    assert json_splice.remove(text, (), "s") == expected


@pytest.mark.parametrize(
    ("text", "why"),
    [('{"a": 1}', "is not there"), ('{"s": 1, "s": 2}', "is repeated"), ('{"s": 1,}', "not plain JSON")],
)
def test_a_removal_that_cannot_be_made_exactly_is_refused(text: str, why: str) -> None:
    with pytest.raises(json_splice.Refused, match=why):
        json_splice.remove(text, (), "s")
