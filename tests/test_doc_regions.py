"""Generated regions: marker parsing and every invalid form (``doc_regions``,
``markdown_facts``), and how the docs check reports a region or a card file
that differs from what is generated.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest
from doc_config import config_text, doc_config
from fake_repo_files import repo_files_on_disk

from stack_intel import agent_card
from stack_intel.config import CONFIG_REL, parse_config
from stack_intel.doc_refs import DocIndex, DocReport
from stack_intel.doc_regions import KINDS, Generated, Region, find_regions, marker_from_html, same_file, state, wrap
from stack_intel.doc_rules import NoPages
from stack_intel.markdown_facts import parse_markdown

BEGIN = "<!-- stack-intel:begin agents -->"
END = "<!-- stack-intel:end agents -->"
STALE_FIX = "run stack-intel doc-sync"


def regions_of(text: str) -> tuple[tuple[Region, ...], list[str]]:
    facts = parse_markdown(text)
    return facts.regions, [problem.message for problem in facts.region_problems]


def problems_of(text: str):
    return parse_markdown(text).region_problems


# ── Marker parsing ───────────────────────────────────────────────────────


def test_a_region_has_its_kind_its_marker_lines_and_the_text_between() -> None:
    text = f"# Title\n\n{BEGIN}\n## Heading\n- item\n{END}\n\nAfter.\n"
    regions, problems = regions_of(text)
    assert problems == []
    assert regions == (Region("agents", (), 3, 6, "## Heading\n- item"),)


def test_an_empty_region_has_an_empty_body() -> None:
    regions, problems = regions_of(f"{BEGIN}\n{END}\n")
    assert problems == []
    assert [region.body for region in regions] == [""]


def test_a_region_body_is_read_with_line_ends_normalized() -> None:
    regions, _ = regions_of(f"{BEGIN}\r\nfirst\r\nsecond\r\n{END}\r\n")
    assert [region.body for region in regions] == ["first\nsecond"]


def test_what_a_region_holds_is_not_extracted() -> None:
    text = f"{BEGIN}\n- see `docs/gone.md` and [x](gone.md) and `GET /nothing`\n\n```sh\nmake gone\n```\n{END}\n`kept.py`\n"
    facts = parse_markdown(text)
    assert [span.text for span in facts.code_spans] == ["kept.py"]
    assert facts.links == ()
    assert facts.fences == ()
    assert [run.text for run in facts.text_runs] == []


def test_a_heading_in_a_region_still_counts_as_an_anchor() -> None:
    facts = parse_markdown(f"{BEGIN}\n## Which tool\n{END}\n")
    assert "which-tool" in facts.anchors


@pytest.mark.parametrize("fence", ["```", "~~~", "````md"])
def test_markers_in_a_code_fence_are_text(fence: str) -> None:
    text = f"{fence}\n{BEGIN}\nx\n{END}\n{fence.split('md', maxsplit=1)[0]}\n"
    facts = parse_markdown(text)
    assert (facts.regions, facts.region_problems) == ((), ())
    assert [line for fence_ in facts.fences for line in fence_.lines] == [BEGIN, "x", END]


def test_markers_in_an_indented_code_block_are_text() -> None:
    facts = parse_markdown(f"Intro.\n\n    {BEGIN}\n    x\n    {END}\n")
    assert (facts.regions, facts.region_problems) == ((), ())


@pytest.mark.parametrize(
    "html",
    [
        "<!-- an ordinary comment -->",
        "<!-- stack-intel:begin agents --> trailing",
        "<!-- other:begin agents -->",
        "<!--\nstack-intel:begin agents\n-->",
        "<div>stack-intel:begin agents</div>",
    ],
)
def test_other_html_is_not_a_marker(html: str) -> None:
    assert marker_from_html(html + "\n", 1, level=0) is None


def test_ordinary_html_around_a_region_is_untouched() -> None:
    text = f'<!-- a note -->\n{BEGIN}\nx\n{END}\n<a href="gone.md">x</a>\n'
    facts = parse_markdown(text)
    assert [region.kind for region in facts.regions] == ["agents"]
    assert [link.href for link in facts.links] == ["gone.md"]


def test_marker_spacing_inside_the_comment_is_free() -> None:
    regions, problems = regions_of("<!--stack-intel:begin   agents-->\nx\n<!--   stack-intel:end agents   -->\n")
    assert problems == []
    assert [region.body for region in regions] == ["x"]


def test_a_list_item_or_a_table_row_before_the_end_marker_does_not_swallow_it() -> None:
    regions, problems = regions_of(f"{BEGIN}\n## T\n- a\n- b\n{END}\n")
    assert problems == []
    assert [region.body for region in regions] == ["## T\n- a\n- b"]
    regions, problems = regions_of(f"{BEGIN}\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n{END}\n")
    assert problems == []
    assert len(regions) == 1


def test_two_regions_and_a_broken_one_between_them() -> None:
    text = f"{BEGIN}\na\n{END}\n<!-- stack-intel:begin nope -->\nb\n<!-- stack-intel:end nope -->\n{BEGIN}\nc\n{END}\n"
    regions, problems = regions_of(text)
    assert [region.body for region in regions] == ["a", "c"]
    assert problems == ["unknown region kind 'nope'"]


# ── Invalid forms ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "line", "message", "fix"),
    [
        (f"{BEGIN}\na\n{BEGIN}\nb\n{END}\n{END}\n", 3, "regions do not nest", "close the region at line 1"),
        (f"{BEGIN}\na\n", 1, "'agents' region is never closed", "add `<!-- stack-intel:end agents -->`"),
        (f"a\n{END}\n", 2, "end marker for 'agents' has no begin marker", "add `<!-- stack-intel:begin agents -->`"),
        (
            f"{BEGIN}\na\n<!-- stack-intel:end other -->\n",
            3,
            "the end marker names 'other', but the region opened at line 1 is 'agents'",
            "write `<!-- stack-intel:end agents -->`",
        ),
        ("<!-- stack-intel:begin -->\n", 1, "names no kind", "<kind>"),
        (
            "<!-- stack-intel:begin agents prefix=/x -->\na\n<!-- stack-intel:end agents -->\n",
            1,
            "unknown argument 'prefix=/x'",
            "takes no arguments",
        ),
        (
            f"{BEGIN}\na\n<!-- stack-intel:end agents now -->\n",
            3,
            "takes only the kind",
            "write `<!-- stack-intel:end agents -->`",
        ),
    ],
)
def test_every_invalid_form_is_reported_with_its_fix(text: str, line: int, message: str, fix: str) -> None:
    facts = parse_markdown(text)
    found = [(p.line, p.message, p.fix) for p in facts.region_problems if message in p.message]
    assert found, facts.region_problems
    assert found[0][0] == line
    assert fix in found[0][2]


@pytest.mark.parametrize(
    "text",
    [f" {BEGIN}\n", f"- item\n\n  {BEGIN}\n", f"> {BEGIN}\n", f"text {BEGIN}\n", f"`{BEGIN}`\n"],
    ids=["indented", "list", "quote", "inline", "code-span"],
)
def test_a_marker_that_is_not_alone_at_the_start_of_a_line_is_plain_text(text: str) -> None:
    facts = parse_markdown(text)
    assert (facts.regions, facts.region_problems) == ((), ())


def test_a_comment_with_another_verb_is_plain_text() -> None:
    facts = parse_markdown("<!-- stack-intel:start agents -->\nx\n<!-- stack-intel:stop agents -->\n")
    assert (facts.regions, facts.region_problems) == ((), ())


MISPLACED_FIX = "put the marker on its own line with a blank line before it"


@pytest.mark.parametrize(
    ("text", "message", "line"),
    [
        (f"<details>\n{BEGIN}\nx\n</details>\n\n{END}\n", "the end marker for 'agents' has no begin marker", 6),
        (f"{BEGIN}\nx\n\n<details>\n{END}\n</details>\n", "the 'agents' region is never closed", 1),
        (f"- item\n  {BEGIN}\n\n{END}\n", "the end marker for 'agents' has no begin marker", 4),
    ],
    ids=["begin-in-details", "end-in-details", "begin-in-list"],
)
def test_an_unpaired_marker_points_at_the_marker_inside_an_html_block_or_list(
    text: str, message: str, line: int
) -> None:
    (problem,) = problems_of(text)
    assert (problem.line, problem.message) == (line, message)
    assert MISPLACED_FIX in problem.fix
    assert "is inside an HTML block, list or quote" in problem.fix


def test_a_marker_inside_a_block_alone_is_text_and_a_plain_unpaired_marker_gets_no_such_hint() -> None:
    assert problems_of(f"<details>\n{BEGIN}\nx\n{END}\n</details>\n") == ()
    (problem,) = problems_of(f"{END}\n")
    assert MISPLACED_FIX not in problem.fix


def test_an_unknown_kind_names_the_version_and_the_kinds_this_one_knows() -> None:
    (problem,) = problems_of("<!-- stack-intel:begin openapi -->\nx\n<!-- stack-intel:end openapi -->\n")
    assert problem.message == "unknown region kind 'openapi'"
    assert f"knows: {', '.join(KINDS)}" in problem.fix
    assert "stack-intel 0" in problem.fix
    assert "a newer stack-intel may know `openapi`" in problem.fix


def test_a_pair_with_a_problem_is_no_region() -> None:
    markers = [marker_from_html("<!-- stack-intel:begin agents x=1 -->\n", 1, level=0)]
    markers.append(marker_from_html("<!-- stack-intel:end agents -->\n", 3, level=0))
    regions, problems = find_regions([m for m in markers if m], ["", "x", ""])
    assert regions == ()
    assert len(problems) == 1


# ── Comparing with what is generated ─────────────────────────────────────


def test_state_compares_the_body_with_what_is_generated() -> None:
    region = Region("agents", (), 1, 3, "a\nb")
    assert state(region, Generated(regions=(("agents", "a\nb"),))) == "ok"
    assert state(region, Generated(regions=(("agents", "a\nc"),))) == "stale"
    assert state(region, Generated()) is None


def test_blank_lines_do_not_make_a_region_stale() -> None:
    generated = Generated(regions=(("agents", "\n## Title\n\n- one\n- two\n"),))
    for body in ("## Title\n- one\n- two", "\n## Title\n\n- one\n\n- two\n\n", "## Title  \n- one\n- two\n"):
        assert state(Region("agents", (), 1, 9, body), generated) == "ok", body
    assert state(Region("agents", (), 1, 9, "## Title\n- one"), generated) == "stale"


@pytest.mark.parametrize(
    ("data", "same"),
    [
        (b"a\nb\n", True),
        (b"a\r\nb\r\n", True),
        (b"a\rb\r", True),
        (b"a\nb", False),
        (b"a\n\nb\n", False),
        (b"\xff\xfe", False),
    ],
)
def test_a_generated_file_is_compared_with_every_line_end_read_as_a_line_end(data: bytes, same: bool) -> None:
    assert same_file(data, "a\nb\n") is same


def test_wrap_puts_the_body_between_the_markers() -> None:
    assert wrap("agents", "x\ny") == f"{BEGIN}\nx\ny\n{END}\n"


# ── In the docs check ────────────────────────────────────────────────────

CONFIG = parse_config(config_text(), CONFIG_REL)
BLOCK = agent_card.render_routing(CONFIG)


def report_for(root: Path, files: dict[str, str], *, generated: Generated | None = None) -> DocReport:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
    cfg = doc_config()
    if generated is not None:
        cfg = dataclasses.replace(cfg, generated=generated)
    repo = repo_files_on_disk(root)
    return DocIndex(root).report(repo, [], [], [], [], True, cfg, pages=NoPages())


def region_refs(report: DocReport, doc: str = "AGENTS.md"):
    return [ref for ref in report.docs[doc].references if ref.kind == "region"]


def test_a_region_that_holds_what_is_generated_is_ok(tmp_path: Path) -> None:
    report = report_for(tmp_path, {"AGENTS.md": f"# Agents\n\n{BLOCK}"})
    (ref,) = region_refs(report)
    assert (ref.status, ref.line, ref.checked, ref.fix) == ("ok", 3, True, None)
    assert report.findings() == []


def test_a_hand_edit_inside_a_region_is_stale_with_the_exact_fix(tmp_path: Path) -> None:
    edited = BLOCK.replace("`rg` with a path", "grep with a path")
    report = report_for(tmp_path, {"AGENTS.md": f"# Agents\n\n{edited}"})
    (finding,) = report.findings()
    assert (finding.file, finding.line, finding.kind, finding.status) == ("AGENTS.md", 3, "region", "stale")
    assert finding.fix == STALE_FIX
    assert (
        finding.message
        == "stale generated text: agents region (differs from what stack-intel generates for this repository)"
    )


def test_a_region_a_formatter_spaced_out_or_squeezed_is_still_current(tmp_path: Path) -> None:
    squeezed = "\n".join(line for line in BLOCK.split("\n") if line.strip()) + "\n"
    spaced = BLOCK.replace("\n- ", "\n\n- ")
    for text in (squeezed, spaced):
        report = report_for(tmp_path, {"AGENTS.md": f"# Agents\n\n{text}"})
        assert [ref.status for ref in region_refs(report)] == ["ok"], text
        assert report.findings() == []


def test_the_stale_fix_names_the_launcher(tmp_path: Path) -> None:
    generated = Generated(regions=(("agents", "x"),), fix="run uv run stack-intel doc-sync")
    report = report_for(tmp_path, {"AGENTS.md": f"{BEGIN}\nold\n{END}\n"}, generated=generated)
    (finding,) = report.findings()
    assert finding.fix == "run uv run stack-intel doc-sync"


def test_a_region_in_a_crlf_file_is_compared_after_line_end_normalization(tmp_path: Path) -> None:
    report = report_for(tmp_path, {"AGENTS.md": ("# Agents\n\n" + BLOCK).replace("\n", "\r\n")})
    assert [ref.status for ref in region_refs(report)] == ["ok"]


def test_references_inside_a_region_are_not_checked(tmp_path: Path) -> None:
    body = BLOCK.replace("`rg`", "`docs/gone.md` `GET /nothing`")
    report = report_for(
        tmp_path,
        {"AGENTS.md": body},
        generated=Generated(regions=(("agents", body.split("\n", 1)[1].rsplit("\n", 2)[0]),)),
    )
    assert [ref.kind for ref in report.docs["AGENTS.md"].references] == ["region"]
    assert report.findings() == []


def test_an_invalid_region_is_a_finding_with_the_fix_from_the_marker_problem(tmp_path: Path) -> None:
    report = report_for(tmp_path, {"AGENTS.md": f"{BEGIN}\nx\n"})
    (finding,) = report.findings()
    assert (finding.kind, finding.status, finding.line) == ("region", "invalid_region", 1)
    assert finding.message == "invalid generated region: marker (the 'agents' region is never closed)"
    assert finding.fix == "add `<!-- stack-intel:end agents -->` after its text"


def test_a_doc_without_markers_has_no_region_reference(tmp_path: Path) -> None:
    report = report_for(tmp_path, {"AGENTS.md": "# Agents\n\nPlain.\n"})
    assert region_refs(report) == []
    assert report.file_references == ()


def test_a_kind_nothing_is_generated_for_is_not_compared(tmp_path: Path) -> None:
    report = report_for(tmp_path, {"AGENTS.md": f"{BEGIN}\nx\n{END}\n"}, generated=Generated())
    assert region_refs(report) == []


def test_a_stale_region_in_a_skill_file_still_fails(tmp_path: Path) -> None:
    skill = f"---\nname: s\ndescription: d\n---\n{BEGIN}\nold\n{END}\n"
    report = report_for(tmp_path, {".claude/skills/s/SKILL.md": skill})
    (ref,) = region_refs(report, ".claude/skills/s/SKILL.md")
    assert ref.status == "stale"


@pytest.mark.parametrize(
    "preamble",
    ["# 0003. Routing\n\nStatus: Superseded\n\n## Context\n\n", "# Guide\n\n## Breaking changes\n\n"],
)
def test_a_stale_region_in_an_old_adr_or_a_history_section_still_fails(tmp_path: Path, preamble: str) -> None:
    report = report_for(tmp_path, {"docs/adr/0003-routing.md": f"{preamble}{BEGIN}\nold\n{END}\n"})
    (ref,) = region_refs(report, "docs/adr/0003-routing.md")
    assert ref.status == "stale"


# ── Card files ───────────────────────────────────────────────────────────


def card_files() -> dict[str, str]:
    return dict(agent_card.generated(CONFIG).files)


def test_card_files_that_hold_what_is_generated_are_ok(tmp_path: Path) -> None:
    report = report_for(tmp_path, {"AGENTS.md": "# A\n", **card_files()})
    assert sorted((ref.doc, ref.status) for ref in report.file_references) == [
        (agent_card.CARD_SUBAGENT, "ok"),
        (agent_card.CARD_SESSION, "ok"),
    ]
    assert report.findings() == []


def test_an_edited_card_file_is_stale_with_the_fix(tmp_path: Path) -> None:
    files = card_files()
    files[agent_card.CARD_SESSION] += "- an extra line\n"
    report = report_for(tmp_path, {"AGENTS.md": "# A\n", **files})
    (finding,) = report.findings()
    assert (finding.file, finding.line, finding.status, finding.fix) == (agent_card.CARD_SESSION, 1, "stale", STALE_FIX)


def test_a_card_file_that_is_not_utf8_is_stale(tmp_path: Path) -> None:
    (tmp_path / ".stack-intel").mkdir()
    (tmp_path / agent_card.CARD_SESSION).write_bytes(b"\xff\xfe broken")
    report = report_for(tmp_path, {"AGENTS.md": "# A\n"})
    assert [(ref.doc, ref.status) for ref in report.file_references] == [(agent_card.CARD_SESSION, "stale")]


def test_a_missing_card_file_is_no_reference(tmp_path: Path) -> None:
    report = report_for(tmp_path, {"AGENTS.md": "# A\n"})
    assert report.file_references == ()


def test_the_subagent_card_is_the_json_a_hook_prints() -> None:
    hook = json.loads(card_files()[agent_card.CARD_SUBAGENT])["hookSpecificOutput"]
    assert hook["hookEventName"] == "SubagentStart"
    assert hook["additionalContext"] == agent_card.card_text(CONFIG, "subagent")
