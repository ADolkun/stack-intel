"""Rebuild the terminal demo of the README, docs/assets/doc-check-demo.svg.

Builds a small repository in a temporary directory whose docs drifted from its code, runs this
checkout's `stack-intel doc-check` on it and renders the captured output as an SVG terminal window.
The text is the command's own; the renderer only colors it, puts each `Fix:` on its own line and
leaves out the informational limitation lines (they name the config tables the demo leaves out).

    uv run --locked python scripts/readme-demo.py

Exit status 1 when the output is not the five kinds of stale reference the demo is meant to show.
"""

import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

from rich.console import Console
from rich.terminal_theme import TerminalTheme
from rich.text import Text

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "docs" / "assets" / "doc-check-demo.svg"
COLUMNS = 100
DISPLAY_WIDTH = 900
COMMIT_DATE = "2026-01-15T10:00:00+00:00"  # fixed, so the commit ids in the output do not change per run

FILES = {
    ".stack-intel/config.toml": '[docs]\nscope = ["README.md", "docs/**/*.md"]\n',
    "README.md": (
        "# Shop\n\n"
        "Start with the [install guide](docs/install.md), then run `npm run dev`.\n"
        "Cut a release with `make release`.\n\n"
        "Rollback steps are in [Deploying](docs/deploy.md#rolling-back).\n"
    ),
    "docs/install.md": ("# Install\n\nTotals come from `CartService`.\n"),
    "docs/deploy.md": "# Deploying\n\n## Rolling back\n\nRe-run the last good release.\n",
    "AGENTS.md": ("# Agents\n\n- Run the tests with `make test`.\n- Pricing rules live in `src/pricing.py`.\n"),
    "src/cart.py": "class CartService:\n    pass\n",
    "src/pricing.py": "def price(item):\n    return item\n",
    "package.json": '{"name": "shop", "scripts": {"dev": "node .", "test": "node --test"}}\n',
    "Makefile": "test:\n\tpytest\n\nrelease:\n\tpython -m build\n",
}

KINDS = ("broken link", "stale path", "symbol not found", "command not found", "broken anchor")

THEME = TerminalTheme(
    (13, 17, 23),
    (230, 237, 243),
    [
        (72, 79, 88),
        (255, 123, 114),
        (63, 185, 80),
        (210, 153, 34),
        (88, 166, 255),
        (188, 140, 255),
        (57, 197, 207),
        (177, 186, 196),
    ],
    [
        (110, 118, 129),
        (255, 161, 152),
        (86, 211, 100),
        (227, 179, 65),
        (121, 192, 255),
        (210, 168, 255),
        (86, 212, 221),
        (240, 246, 252),
    ],
)

TEMPLATE = """<svg class="{unique_id}-terminal" viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" \
role="img" aria-labelledby="{unique_id}-title">
    <title id="{unique_id}-title">Output of stack-intel doc-check on a repository whose docs drifted from its \
code</title>
    <style>
    .{unique_id}-matrix {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "DejaVu Sans Mono", monospace; \
font-size: {char_height}px; line-height: {line_height}px; font-variant-east-asian: full-width; }}
    .{unique_id}-title {{ font-size: 18px; font-weight: bold; font-family: ui-monospace, SFMono-Regular, Menlo, \
Consolas, monospace; }}
    {styles}
    </style>
    <defs><clipPath id="{unique_id}-clip-terminal"><rect x="0" y="0" width="{terminal_width}" \
height="{terminal_height}" /></clipPath>{lines}</defs>
    {chrome}
    <g transform="translate({terminal_x}, {terminal_y})" clip-path="url(#{unique_id}-clip-terminal)">{backgrounds}<g \
class="{unique_id}-matrix">{matrix}</g></g>
</svg>
"""


def isolated_env() -> dict[str, str]:
    """An environment with no git setting of the user's: each could move the commit ids or which files are committed."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return env | {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "XDG_CONFIG_HOME": os.devnull,
        "GIT_AUTHOR_NAME": "demo",
        "GIT_AUTHOR_EMAIL": "demo@example.com",
        "GIT_AUTHOR_DATE": COMMIT_DATE,
        "GIT_COMMITTER_NAME": "demo",
        "GIT_COMMITTER_EMAIL": "demo@example.com",
        "GIT_COMMITTER_DATE": COMMIT_DATE,
    }


def git(repo: Path, *args: str) -> None:
    command = ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args]
    subprocess.run(command, cwd=repo, check=True, capture_output=True, env=isolated_env())


def build_repo(repo: Path) -> None:
    git(repo, "init", "-q", "--object-format=sha1")
    for name, text in FILES.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "Add the shop")
    git(repo, "mv", "docs/install.md", "docs/setup.md")
    git(repo, "mv", "src/pricing.py", "src/prices.py")
    (repo / "src" / "cart.py").write_text("class Cart:\n    pass\n", encoding="utf-8")
    (repo / "package.json").write_text('{"name": "shop", "scripts": {"test": "node --test"}}\n', encoding="utf-8")
    (repo / "Makefile").write_text("test:\n\tpytest\n", encoding="utf-8")
    (repo / "docs" / "deploy.md").write_text(
        "# Deploying\n\n## Roll back a release\n\nRe-run the last good release.\n", encoding="utf-8"
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "Rename things")


def run_doc_check(repo: Path) -> list[str]:
    result = subprocess.run(
        [sys.executable, "-m", "stack_intel.cli", "doc-check", "--repo-root", str(repo)],
        capture_output=True,
        text=True,
        check=False,
        env=isolated_env(),
    )
    if result.returncode != 1:
        sys.exit(f"doc-check exited {result.returncode}, expected 1:\n{result.stdout}{result.stderr}")
    return [line for line in (result.stderr + result.stdout).splitlines() if line and not line.startswith(("ⓘ", "  •"))]


def wrapped(line: str) -> list[Text]:
    finding = re.match(r"(?P<where>\S+?:\d+:) (?P<what>.*?)\.? Fix: (?P<fix>.*)$", line)
    if finding is None:
        return [Text(row, style="bold red") for row in textwrap.wrap(line, COLUMNS, subsequent_indent="  ")]
    rows = []
    for row in textwrap.wrap(f"{finding['where']} {finding['what']}.", COLUMNS, subsequent_indent="    "):
        text = Text(row)
        if row.startswith(finding["where"]):
            text.stylize("bold cyan", 0, len(finding["where"]))
        rows.append(text)
    fix_rows = textwrap.wrap(finding["fix"], COLUMNS, initial_indent="    Fix: ", subsequent_indent="         ")
    for number, row in enumerate(fix_rows):
        text = Text(row, style="green")
        if number == 0:
            text.stylize("bold green", 4, 8)
        rows.append(text)
    return rows


def render(lines: list[str]) -> str:
    console = Console(record=True, width=COLUMNS, file=io.StringIO(), force_terminal=True, color_system="truecolor")
    console.print(Text.assemble(("$ ", "bright_black"), ("stack-intel doc-check", "bold")))
    for line in lines:
        for row in wrapped(line):
            console.print(row, soft_wrap=True)
    svg = console.export_svg(title="stack-intel doc-check", theme=THEME, code_format=TEMPLATE)
    return finish(svg)


def finish(svg: str) -> str:
    svg = svg.replace('stroke="rgba(255,255,255,0.35)" stroke-width="1"', 'stroke="#30363d" stroke-width="2"')
    box = re.search(r'viewBox="0 0 ([\d.]+) ([\d.]+)"', svg)
    if box is None:
        raise SystemExit("the exported SVG has no viewBox")
    width, height = (float(value) for value in box.groups())
    return svg.replace("<svg ", f'<svg width="{DISPLAY_WIDTH}" height="{round(DISPLAY_WIDTH * height / width)}" ', 1)


def main() -> None:
    work = Path(tempfile.mkdtemp(prefix="readme-demo-"))
    try:
        build_repo(work)
        lines = run_doc_check(work)
    finally:
        shutil.rmtree(work.resolve())
    text = "\n".join(lines)
    missing = [kind for kind in KINDS if kind not in text]
    if missing:
        sys.exit(f"the demo no longer shows: {', '.join(missing)}\n{text}")
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(render(lines), encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
