"""What the ``env`` reader does with every shape of reference to an environment source: a literal
read gives a name, a write and a child process's environment give nothing, and anything else is
``unseen`` with its line, so a table is never presented as complete while a read is missing."""

from __future__ import annotations

import pytest

from stack_intel.env_reads import EnvReads, env_reads


def read(rel: str, source: str) -> EnvReads:
    return env_reads(rel, source.encode())


def names(rel: str, source: str) -> list[str]:
    found = read(rel, source)
    assert found.unseen == (), found.unseen
    return sorted(found.names)


def unseen(rel: str, source: str) -> list[tuple[int, str]]:
    found = read(rel, source)
    assert found.unseen, f"nothing was flagged in {source!r}"
    return list(found.unseen)


# ── Python: literal reads ────────────────────────────────────────────────

PY_LITERALS = [
    ('import os\nos.environ["A"]\n', ["A"]),
    ('import os\nos.environ.get("A")\nos.environ.get("B", "x")\n', ["A", "B"]),
    ('import os\nos.environ.pop("A")\nos.environ.pop("B", None)\n', ["A", "B"]),
    ('import os\nos.environ.setdefault("A", "1")\n', ["A"]),
    ('import os\n"A" in os.environ\n"B" not in os.environ\n', ["A", "B"]),
    ('import os\nos.getenv("A")\nos.getenv("B", "x")\nos.getenv(key="C")\n', ["A", "B", "C"]),
    ('import os\nos.environb[b"A"]\nos.getenvb(b"B")\nos.environb.get(b"C")\n', ["A", "B", "C"]),
    ('import os as o\no.environ["A"]\no.getenv("B")\n', ["A", "B"]),
    ('from os import environ, getenv\nenviron["A"]\ngetenv("B")\n', ["A", "B"]),
    ('from os import environ as e, getenv as g\ne["A"]\ng("B")\ne.get("C")\n', ["A", "B", "C"]),
    ('import os.path\nos.environ["A"]\n', ["A"]),
    ('import os\nos.environ["A"] += "x"\n', ["A"]),
    ('from os import environb, getenvb\nenvironb[b"A"]\ngetenvb(b"B")\n', ["A", "B"]),
]


@pytest.mark.parametrize(("source", "expected"), PY_LITERALS)
def test_a_literal_python_read_gives_its_name(source: str, expected: list[str]) -> None:
    assert names("a.py", source) == expected


# ── Python: writes and the environment handed to a child ─────────────────

PY_IGNORED = [
    'import os\nos.environ["A"] = "1"\n',
    'import os\ndel os.environ["A"]\n',
    'import os\nos.putenv("A", "1")\nos.unsetenv("A")\n',
    'import os\nos.environ.update(A="1")\nos.environ.update({"B": "1"})\nos.environ.clear()\n',
    "import os, subprocess\nsubprocess.run(['x'], env=os.environ)\n",
    "import os, subprocess\nsubprocess.run(['x'], env={**os.environ, 'A': '1'})\n",
    "import os, subprocess\nsubprocess.run(['x'], env={'A': '1', **os.environ})\n",
    "import os, subprocess\nsubprocess.run(['x'], env=dict(os.environ, A='1'))\n",
    "import os, subprocess\nsubprocess.run(['x'], env=os.environ.copy())\n",
    "from os import environ\nimport subprocess\nsubprocess.Popen(['x'], env=environ)\n",
    "import os, subprocess\nsubprocess.run(['x'], env=os.environb)\n",
]


@pytest.mark.parametrize("source", PY_IGNORED)
def test_a_python_write_or_a_child_environment_reads_nothing(source: str) -> None:
    assert names("a.py", source) == []


# ── Python: everything else is unseen ────────────────────────────────────

PY_UNSEEN = [
    ("import os\nos.environ[key]\n", "reads a name that is not a string literal"),
    ("import os\nos.environ.get(key)\n", "reads a name that is not a string literal"),
    ("import os\nos.environ.get(*args)\n", "reads a name that is not a string literal"),
    ('import os\nos.getenv(f"A_{x}")\n', "reads a name that is not a string literal"),
    ("import os\nos.getenv()\n", "reads a name that is not a string literal"),
    ('import os\nos.environ[b"A\\xff"]\n', "reads a name that is not a string literal"),
    ("import os\nkey in os.environ\n", "reads a name that is not a string literal"),
    ("import os\nx = os.environ\n", "uses the whole environment"),
    ("import os\nfor k in os.environ:\n    pass\n", "uses the whole environment"),
    ("import os\nos.environ.items()\n", "uses the whole environment"),
    ("import os\nos.environ.keys()\nos.environ.values()\n", "uses the whole environment"),
    ("import os\nos.environ.popitem()\n", "uses the whole environment"),
    ("import os\nx = os.environ.copy()\n", "uses the whole environment"),
    ("import os\nx = dict(os.environ)\n", "uses the whole environment"),
    ("import os\nx = {**os.environ}\n", "uses the whole environment"),
    ("import os\nf(os.environ)\n", "uses the whole environment"),
    ("import os\nlen(os.environ)\n", "uses the whole environment"),
    ("import os\nreturn_value = os.environ | {}\n", "uses the whole environment"),
    ("import os\nrun(f(os.environ), env=1)\n", "uses the whole environment"),
    ("import os\nrun(env=f(os.environ))\n", "uses the whole environment"),
    ("import os\nrun(env=[os.environ])\n", "uses the whole environment"),
    ("import os\nrun(env=dict(A=1, **os.environ))\n", "uses the whole environment"),
    ("import os\nos.execve('x', [], os.environ)\n", "uses the whole environment"),
    ("import os\nenv = os.environ\nrun(env=env)\n", "uses the whole environment"),
    ("import os\nf = os.getenv\n", "uses getenv as a value"),
    ("import os\nmap(os.getenv, names)\n", "uses getenv as a value"),
    ("import os\nx = os\n", "uses os as a value"),
    ("import os\ngetattr(os, 'environ')\n", "uses os as a value"),
    ("import os\nvars(os)\n", "uses os as a value"),
    ("import os\nos.__dict__['environ']\n", "reads os.__dict__"),
    ("from os import *\ngetenv('A')\n", "imports * from os"),
    ("from os import environ\nx = environ.items()\n", "uses the whole environment"),
    ("from os import environ\nx = environ\n", "uses the whole environment"),
    ("from os import getenv\nx = getenv\n", "uses getenv as a value"),
    ("import os\nos.environ = {}\n", "rebinds environ"),
    ("import os\nos.getenv(\n", "could not be parsed as Python"),
    ("import environs\nenv = environs.Env()\n", "imports environs"),
    ("import environ\nenv = environ.Env()\n", "imports environ"),
    ("from environ import Env\n", "imports environ"),
    ("from decouple import config\n", "imports decouple"),
    ("import decouple\n", "imports decouple"),
    ("from starlette.config import Config\n", "imports starlette.config"),
    ("from starlette import config\n", "imports starlette.config"),
    ("import starlette.config\n", "imports starlette.config"),
]


@pytest.mark.parametrize(("source", "why"), PY_UNSEEN)
def test_any_other_use_of_the_python_environment_is_unseen_with_its_line(source: str, why: str) -> None:
    found = unseen("a.py", source + "# environ\n")
    assert any(why in text for _, text in found), found
    assert all(line >= 1 for line, _ in found)


def test_an_unseen_python_use_names_its_line() -> None:
    source = 'import os\n\nA = os.environ["A"]\nB = os.environ\nC = 1\n'
    assert unseen("a.py", source) == [(4, "uses the whole environment")]


def test_a_python_file_with_a_literal_and_a_dynamic_read_gives_the_name_and_flags_the_rest() -> None:
    found = read("a.py", 'import os\nos.getenv("A")\nos.getenv(k)\n')
    assert found.names == {"A"} and [line for line, _ in found.unseen] == [3]


def test_a_python_file_without_an_environment_word_is_never_parsed() -> None:
    assert read("a.py", "def (:\n") == EnvReads()


def test_a_python_file_that_is_not_utf8_is_unseen_not_a_crash() -> None:
    found = env_reads("a.py", b"# -*- coding: utf-8 -*-\nimport os\nos.getenv('A')\nx = '\xe9'\n")
    assert found.names == frozenset() and found.unseen and "could not be parsed" in found.unseen[0][1]


def test_a_shadowed_os_is_not_the_environment() -> None:
    assert names("a.py", 'import json as os\nos.environ["E"]\n') == []
    assert names("a.py", 'import os\nimport os.path as p\np.environ["F"]\nos.getenv("G")\n') == ["G"]


# ── TypeScript and JavaScript: literal reads ─────────────────────────────

JS_LITERALS = [
    ("process.env.A; process.env.B;", ["A", "B"]),
    ("process.env[\"A\"]; process.env['B'];", ["A", "B"]),
    ("process?.env?.A; process.env?.B; process?.env.C;", ["A", "B", "C"]),
    ('process?.env?.["A"];', ["A"]),
    ("import.meta.env.A; import.meta.env?.B;", ["A", "B"]),
    ('import.meta.env["A"];', ["A"]),
    ("Bun.env.A; Bun.env['B']", ["A", "B"]),
    ("globalThis.process.env.A; global.process.env.B; window.process.env.C; self.process.env.D;", ["A", "B", "C", "D"]),
    ("const { A, B } = process.env;", ["A", "B"]),
    ("const { A, B: renamed, C = 'x', 'D': d } = process.env;", ["A", "B", "C", "D"]),
    ("({ A } = process.env);", ["A"]),
    ("function f({ A, B } = process.env) {}", ["A", "B"]),
    ("const { VITE_A } = import.meta.env;", ["VITE_A"]),
    ("const { A } = Bun.env;", ["A"]),
    ("const { A = (1, 2) } = process.env;", ["A"]),
    ("\"A\" in process.env; 'B' in process.env;", ["A", "B"]),
    ("process.env.A!; process.env.B as string;", ["A", "B"]),
    ("process.env.A ||= 'x'; process.env.B ??= 'y'; process.env.C += 'z';", ["A", "B", "C"]),
    ("const s = `a ${process.env.A} b ${`c${process.env.B}`}`;", ["A", "B"]),
    ("if (a) { process.env.A } else { /re/.test(process.env.B) }", ["A", "B"]),
    ("import process from 'node:process'; process.env.A;", ["A"]),
    ("import * as process from 'node:process'; process.env.A;", ["A"]),
    ("const process = require('node:process'); process.env.A;", ["A"]),
]


@pytest.mark.parametrize(("source", "expected"), JS_LITERALS)
def test_a_literal_script_read_gives_its_name(source: str, expected: list[str]) -> None:
    assert names("a.ts", source) == expected


JS_IGNORED = [
    "process.env.A = 'x';",
    "process.env['A'] = 'x';",
    "delete process.env.A;",
    "delete process.env['A'];",
    "process.env.A=1;",
    "spawn('x', [], { env: process.env });",
    "spawn('x', [], { cwd: '.', env: process.env, stdio: 'inherit' });",
    "spawn('x', { env: { ...process.env, A: '1' } });",
    "spawn('x', { env: { A: '1', ...process.env } });",
    "spawn('x', { 'env': process.env });",
    "spawn('x', { env: Bun.env });",
    "const x = typeof process !== 'undefined' && process.argv; process.exit(1);",
    "Bun.serve({}); Bun.file('x');",
    "const s = 'process.env.A'; const t = `process.env.B`; // process.env.C\n/* process.env.D */",
    "const re = /process.env.A/;",
    "foo.process.env.A;",
]


@pytest.mark.parametrize("source", JS_IGNORED)
def test_a_script_write_or_a_child_environment_or_text_that_is_not_code_reads_nothing(source: str) -> None:
    assert names("a.ts", source) == []


# ── TypeScript and JavaScript: everything else is unseen ─────────────────

JS_UNSEEN = [
    ("process.env[key];", "reads a name that is not a string literal"),
    ("process.env[`A`];", "reads a name that is not a string literal"),
    ("process.env['A' + b];", "reads a name that is not a string literal"),
    ("process.env.hasOwnProperty('A');", "not a variable"),
    ("const e = process.env;", "uses the whole environment"),
    ("Object.keys(process.env);", "uses the whole environment"),
    ("Object.entries(process.env);", "uses the whole environment"),
    ("run({ ...process.env });", "uses the whole environment"),
    ("run({ ...process.env, A: 1 });", "uses the whole environment"),
    ("JSON.stringify(process.env);", "uses the whole environment"),
    ("f(process.env);", "uses the whole environment"),
    ("const o = cond ? env : process.env;", "uses the whole environment"),
    ("spawn('x', { cwd: process.env });", "uses the whole environment"),
    ("spawn('x', { notenv: process.env });", "uses the whole environment"),
    ("spawn('x', { env: { ...process.env, ...other } }, process.env);", "uses the whole environment"),
    ("const { A, ...rest } = process.env;", "rest or computed key"),
    ("const { [k]: v } = process.env;", "rest or computed key"),
    ("const { env } = process;", "uses process as a value"),
    ("const { env: { A } } = process;", "uses process as a value"),
    ("const p = process; p.env.A;", "uses process as a value"),
    ("f(process);", "uses process as a value"),
    ("process['env'].A;", "indexes process"),
    ("process[k].A;", "indexes process"),
    ("Bun[k];", "indexes Bun"),
    ("const b = Bun;", "uses Bun as a value"),
    ("globalThis.process.env;", "uses the whole environment"),
    ("import.meta.env;", "uses the whole environment"),
    ("const m = import.meta.env;", "uses the whole environment"),
    ("f(import.meta.env);", "uses the whole environment"),
    ("import { env } from 'node:process';", "imports env from node:process"),
    ("import { env as e } from 'process';", "imports env from process"),
    ("import process, { env } from 'node:process';", "imports env from node:process"),
    ("import { env } from 'bun';", "imports env from bun"),
    ("const { env } = require('node:process');", "imports env from node:process"),
    ("const { A, ...r } = require('process'); const x = process.env.B;", "imports env from process"),
    ("import { A } from '$env/static/private';", "imports $env/static/private"),
    ("import { env } from '$env/dynamic/private';", "imports $env/dynamic/private"),
    ("import { A } from 'astro:env/server';", "imports astro:env/server"),
    ("import { cleanEnv } from 'envalid';", "imports envalid"),
    ("import { createEnv } from '@t3-oss/env-nextjs';", "imports @t3-oss/env-nextjs"),
    ("import { str } from 'env-var';", "imports env-var"),
]


@pytest.mark.parametrize(("source", "why"), JS_UNSEEN)
def test_any_other_use_of_the_script_environment_is_unseen_with_its_line(source: str, why: str) -> None:
    found = unseen("a.ts", source + "\n// env")
    assert any(why in text for _, text in found), found


def test_an_unseen_script_use_names_its_line() -> None:
    assert unseen("a.js", "const a = process.env.A;\n\nconst b = process.env;\n") == [(3, "uses the whole environment")]


def test_a_script_file_that_is_not_utf8_is_unseen_not_decoded_with_replacements() -> None:
    assert env_reads("a.ts", b"const a = process.env.A; // \xff\n").unseen == ((1, "is not UTF-8"),)


def test_a_script_file_without_an_env_word_is_not_read() -> None:
    assert read("a.ts", "const p = process;\n") == EnvReads()


def test_a_jsx_apostrophe_does_not_hide_a_read() -> None:
    assert names("a.tsx", "const a = <p>Don't</p>;\nconst b = process.env.A;\n") == ["A"]


def test_a_division_is_not_a_regular_expression() -> None:
    assert names("a.ts", "const r = a / b; const c = process.env.A; const d = e / f;") == ["A"]


# ── Vue, Svelte and Astro ────────────────────────────────────────────────


def test_the_script_blocks_of_a_vue_or_svelte_file_are_read() -> None:
    source = '<template><p>process</p></template>\n<script setup lang="ts">\nconst a = process.env.A\n</script>\n'
    assert names("a.vue", source) == ["A"]
    assert names("a.svelte", "<script>\n  const a = import.meta.env.B;\n</script>\n<p>x</p>\n") == ["B"]


def test_the_frontmatter_and_the_scripts_of_an_astro_file_are_read() -> None:
    source = "---\nconst a = import.meta.env.A;\n---\n<h1>x</h1>\n<script>\n  const b = process.env.B;\n</script>\n"
    assert names("a.astro", source) == ["A", "B"]


def test_a_source_outside_the_script_of_an_embedded_file_is_unseen_with_its_line() -> None:
    found = unseen("a.astro", "---\nconst a = 1;\n---\n<p>{import.meta.env.PUBLIC_X}</p>\n")
    assert found == [(4, "reads the environment outside its <script>, which is not read")]
    found = unseen("a.svelte", "<script>\nlet a = 1;\n</script>\n<p>{process.env.A}</p>\n")
    assert [line for line, _ in found] == [4]


def test_the_word_process_in_markup_is_not_a_source() -> None:
    assert names(
        "a.vue", "<template><p>Process the order</p></template>\n<script>\nconst a = process.env.A\n</script>\n"
    ) == ["A"]


def test_a_dynamic_read_in_an_embedded_script_is_unseen_at_its_line_in_the_file() -> None:
    assert unseen("a.vue", "<template/>\n<script>\nconst a = process.env[k]\n</script>\n")[0][0] == 3


# ── Go and Rust ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("rel", "source"),
    [
        ("a.go", 'package main\nfunc f() { _ = os.Getenv("A") }\n'),
        ("a.go", 'package main\nfunc f() { _, _ = os.LookupEnv("A") }\n'),
        ("a.go", "package main\nfunc f() { _ = os.Environ() }\n"),
        ("a.rs", 'fn f() { let _ = std::env::var("A"); }\n'),
        ("a.rs", 'fn f() { let _ = env::var_os("A"); }\n'),
        ("a.rs", "fn f() { for _ in env::vars() {} }\n"),
        ("a.rs", 'const A: &str = env!("A");\n'),
        ("a.rs", 'const A: Option<&str> = option_env!("A");\n'),
    ],
)
def test_a_go_or_rust_read_blocks_the_table(rel: str, source: str) -> None:
    found = read(rel, source)
    assert found.names == frozenset() and [line for line, _ in found.unseen] == [2 if rel.endswith("go") else 1]
    assert "Go and Rust reads are not read yet" in found.unseen[0][1]


def test_go_and_rust_without_a_read_are_fine() -> None:
    assert read("a.go", "package main\nfunc main() {}\n") == EnvReads()
    assert read("a.rs", "fn main() { let environment = 1; }\n") == EnvReads()
