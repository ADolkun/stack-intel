"""What the ``env`` reader does with every shape of reference to an environment source: a literal
read gives a name, a write and a child process's environment give nothing, and anything else is
``unseen`` with its line, so a table is never presented as complete while a read is missing.
"""

from __future__ import annotations

import pytest

from stack_intel import code_paths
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
    ("import os\nf('x', [], os.environ)\n", "uses the whole environment"),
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
    assert found.names == {"A"}
    assert [line for line, _ in found.unseen] == [3]


def test_a_python_file_without_an_environment_word_is_never_parsed() -> None:
    assert read("a.py", "def (:\n") == EnvReads()


def test_a_python_file_that_is_not_utf8_is_unseen_not_a_crash() -> None:
    found = env_reads("a.py", b"# -*- coding: utf-8 -*-\nimport os\nos.getenv('A')\nx = '\xe9'\n")
    assert found.names == frozenset()
    assert found.unseen
    assert "could not be parsed" in found.unseen[0][1]


def test_a_shadowed_os_is_not_the_environment() -> None:
    assert names("a.py", 'import json as os\nos.environ["E"]\n') == []
    assert names("a.py", 'import os\nimport os.path as p\np.environ["F"]\nos.getenv("G")\n') == ["G"]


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
    "import { spawn, execFile } from 'node:child_process'; spawn('x', [], { env: process.env });",
    (
        "import { spawn, execFile } from 'node:child_process'; spawn('x', [], { cwd: '.', env: process.env, "
        "stdio: 'inherit' });"
    ),
    "import { spawn, execFile } from 'node:child_process'; spawn('x', { env: { ...process.env, A: '1' } });",
    "import { spawn, execFile } from 'node:child_process'; spawn('x', { env: { A: '1', ...process.env } });",
    "import { spawn, execFile } from 'node:child_process'; spawn('x', { 'env': process.env });",
    "import { spawn, execFile } from 'node:child_process'; spawn('x', { env: Bun.env });",
    "const x = typeof process !== 'undefined' && process.argv; process.exit(1);",
    "Bun.serve({}); Bun.file('x');",
    "const s = 'process.env.A'; const t = `process.env.B`; // process.env.C\n/* process.env.D */",
    "const re = /process.env.A/;",
    "foo.process.env.A;",
]


@pytest.mark.parametrize("source", JS_IGNORED)
def test_a_script_write_or_a_child_environment_or_text_that_is_not_code_reads_nothing(source: str) -> None:
    assert names("a.ts", source) == []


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


def test_the_script_blocks_of_a_vue_or_svelte_file_are_read() -> None:
    source = '<template><p>process</p></template>\n<script setup lang="ts">\nconst a = process.env.A\n</script>\n'
    assert names("a.vue", source) == ["A"]
    assert names("a.svelte", "<script>\n  const a = import.meta.env.B;\n</script>\n<p>x</p>\n") == ["B"]


@pytest.mark.parametrize("end", ["</script>", "</SCRIPT >", "</script\t\n bar>"])
def test_a_script_block_ends_at_any_end_tag_html_accepts(end: str) -> None:
    source = f"<script>\nconst a = process.env.A\n{end}\n<p>{{process.env.B}}</p>\n"
    found = read("a.svelte", source)
    assert sorted(found.names) == ["A"]
    assert [line for line, _ in found.unseen] == [source.count("\n", 0, source.index("<p>")) + 1]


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
    assert found.names == frozenset()
    assert [line for line, _ in found.unseen] == [2 if rel.endswith("go") else 1]
    assert "Go and Rust reads are not read yet" in found.unseen[0][1]


def test_go_and_rust_without_a_read_are_fine() -> None:
    assert read("a.go", "package main\nfunc main() {}\n") == EnvReads()
    assert read("a.rs", "fn main() { let environment = 1; }\n") == EnvReads()


@pytest.mark.parametrize(
    ("rel", "source", "line"),
    [
        ("a.go", 'package main\nimport "github.com/kelseyhightower/envconfig"\n', 2),
        ("a.go", 'package main\nimport "github.com/caarlos0/env/v11"\n', 2),
        ("a.go", 'package main\nimport env "github.com/caarlos0/env"\n', 2),
        ("a.go", "package main\nfunc f() { viper.AutomaticEnv() }\n", 2),
        ("a.go", 'package main\nfunc f() { v.BindEnv("a") }\n', 2),
        ("a.rs", "fn f() { let c: Config = envy::from_env().unwrap(); }\n", 1),
        ("a.rs", 'fn f() { let _ = dotenvy::var("A"); }\n', 1),
    ],
)
def test_a_go_or_rust_environment_library_blocks_the_table(rel: str, source: str, line: int) -> None:
    found = read(rel, source)
    assert [at for at, _ in found.unseen] == [line]
    assert "environment library" in found.unseen[0][1]


def test_a_go_import_of_another_package_is_fine() -> None:
    assert (
        read("a.go", 'package main\nimport "github.com/caarlos0/envconfig2"\nimport "github.com/spf13/cobra"\n')
        == EnvReads()
    )


CLICK_NAMES = [
    ('import click\n@click.option("--a", envvar="A_VAR")\ndef f(a): ...\n', ["A_VAR"]),
    ('import click\n@click.option("--a", envvar=["A", "B"])\ndef f(a): ...\n', ["A", "B"]),
    ('import click\n@click.argument("a", envvar=("A", "B"))\ndef f(a): ...\n', ["A", "B"]),
    ('import click\nclick.Option(["--a"], envvar="A")\nclick.Argument(["a"], envvar="B")\n', ["A", "B"]),
    ('import click as c\n@c.option("--a", envvar="A")\ndef f(a): ...\n', ["A"]),
    (
        (
            'from click import option as opt, argument\n@opt("--a", envvar="A")\n@argument("b", envvar="B")\n'
            "def f(a, b): ...\n"
        ),
        ["A", "B"],
    ),
    ('from click.core import Option\nOption(["--a"], envvar="A")\n', ["A"]),
    (
        (
            'import typer\ndef f(a: str = typer.Option("x", envvar="A"), b: str = typer.Argument(..., '
            'envvar=["B"])): ...\n'
        ),
        ["A", "B"],
    ),
    ('from typer import Option\ndef f(a: str = Option(envvar="A")): ...\n', ["A"]),
    ('import click\n@click.option("--a")\n@click.command()\ndef f(a): ...\n', []),
    ("class option:\n    pass\n@option(envvar=X)\ndef f(): ...\n", []),
]


@pytest.mark.parametrize(("source", "expected"), CLICK_NAMES)
def test_a_click_or_typer_envvar_is_a_variable_it_reads(source: str, expected: list[str]) -> None:
    assert names("a.py", source) == expected


@pytest.mark.parametrize(
    ("source", "why"),
    [
        ("import click\n@click.option('--a', envvar=NAME)\ndef f(a): ...\n", "envvar= that is not a string"),
        ("import click\n@click.option('--a', envvar=['A', B])\ndef f(a): ...\n", "envvar= that is not a string"),
        ("import click\n@click.option('--a', **common)\ndef f(a): ...\n", "** arguments"),
        ("import typer\ndef f(a: str = typer.Option(envvar=f'{P}A')): ...\n", "envvar= that is not a string"),
        ("import click\nopt = click.option\n", "as a value"),
        ("import click\nclass Mine(click.Option):\n    pass\n", "as a value"),
        ("from click import option\nimport functools\np = functools.partial(option, envvar='A')\n", "as a value"),
        (
            "import click\n@click.group(context_settings={'auto_envvar_prefix': 'APP'})\ndef f(): ...\n",
            "auto_envvar_prefix",
        ),
        (
            "import click\n@click.command(context_settings=dict(auto_envvar_prefix='APP'))\ndef f(): ...\n",
            "auto_envvar_prefix",
        ),
        ("import click\nf(auto_envvar_prefix='APP')\n", "auto_envvar_prefix"),
        ("import click\nctx.auto_envvar_prefix = 'APP'\n", "auto_envvar_prefix"),
        ("import typer\napp()\nmain(auto_envvar_prefix='X')\n", "auto_envvar_prefix"),
    ],
)
def test_a_click_option_the_reader_cannot_name_blocks_the_table(source: str, why: str) -> None:
    assert any(why in found for _, found in unseen("a.py", source))


PATCH_DICT = [
    "import os\nfrom unittest import mock\nwith mock.patch.dict(os.environ, {'A': '1'}):\n    pass\n",
    "import os\nfrom unittest.mock import patch\n@patch.dict(os.environ, {'A': '1'}, clear=True)\ndef test(): ...\n",
    "import os\nimport unittest.mock\nwith unittest.mock.patch.dict(os.environ, A='1'):\n    pass\n",
    "import os\nimport mock\n@mock.patch.dict(os.environ, {'A': '1'})\ndef test(): ...\n",
    "import os\nfrom unittest.mock import patch as p\nwith p.dict(os.environ, {}):\n    pass\n",
]


@pytest.mark.parametrize("source", PATCH_DICT)
def test_patching_the_environment_is_a_write(source: str) -> None:
    assert names("a.py", source) == []


def test_a_read_inside_a_patched_environment_still_gives_its_name() -> None:
    source = (
        "import os\nfrom unittest import mock\nwith mock.patch.dict(os.environ, {'A': '1'}):\n    os.environ['B']\n"
    )
    assert names("a.py", source) == ["B"]


def test_patching_something_else_with_the_environment_is_not_a_write() -> None:
    source = "import os\nfrom unittest import mock\nmock.patch.dict(other, os.environ)\n"
    assert unseen("a.py", source)[0][0] == 3


COPIES = [
    "import os, subprocess\nenv = os.environ.copy()\nsubprocess.run(['x'], env=env)\n",
    "import os, subprocess\nenv = dict(os.environ)\nenv['A'] = '1'\nsubprocess.run(['x'], env=env)\n",
    "import os, subprocess\nenv = {**os.environ, 'A': '1'}\nsubprocess.Popen(['x'], env=env)\n",
    "import os, subprocess\nenv = dict(os.environ, A='1')\nsubprocess.check_call(['x'], env=env)\n",
    "import os, subprocess\nenv: dict[str, str] = os.environ.copy()\nsubprocess.run(['x'], env=env)\n",
    (
        "import os, subprocess\n\n\ndef run():\n    env = os.environ.copy()\n    env.update(A='1')\n"
        "    env.pop('B', None)\n    env.setdefault('C', 'x')\n    del env['D']\n    env.clear()\n"
        "    subprocess.run(['x'], env=env)\n    subprocess.run(['y'], env=env)\n"
    ),
]


@pytest.mark.parametrize("source", COPIES)
def test_a_copy_of_the_environment_used_only_for_writes_and_env_arguments_is_a_hand_off(source: str) -> None:
    assert names("a.py", source) == []


@pytest.mark.parametrize(
    ("source", "line"),
    [
        ("import os, subprocess\nenv = os.environ.copy()\nenv.get('A')\nsubprocess.run(['x'], env=env)\n", 3),
        ("import os, subprocess\nenv = os.environ.copy()\nx = env['A']\nsubprocess.run(['x'], env=env)\n", 3),
        ("import os, subprocess\nenv = os.environ.copy()\nsubprocess.run(['x'], env=env)\nreturn_value = env\n", 4),
        ("import os, subprocess\nenv = os.environ.copy()\nsubprocess.run(['x'], env=env)\nf(env)\n", 4),
        ("import os, subprocess\nenv = os.environ.copy()\nsubprocess.run(['x'], env=env)\nfor k in env: ...\n", 4),
        ("import os, subprocess\nenv = os.environ.copy()\nsubprocess.run(['x'], env=env)\nenv.items()\n", 4),
        ("import os, subprocess\nenv = os.environ.copy()\nsubprocess.run(['x'], env=env)\nx = env.pop('A')\n", 4),
        (
            (
                "import os, subprocess\nenv = os.environ.copy()\nsubprocess.run(['x'], env=env)\n"
                "x = env.setdefault('A', '')\n"
            ),
            4,
        ),
    ],
)
def test_any_other_use_of_a_copy_blocks_the_table_at_that_line(source: str, line: int) -> None:
    assert line in [at for at, _ in unseen("a.py", source)]


@pytest.mark.parametrize(
    "source",
    [
        "import os, subprocess\nenv = os.environ.copy()\nenv = {}\nsubprocess.run(['x'], env=env)\n",
        "import os, subprocess\nenv = os.environ.copy()\nfor env in x: ...\nsubprocess.run(['x'], env=env)\n",
        "import os, subprocess\nenv = os.environ.copy()\ndef f(env): ...\nsubprocess.run(['x'], env=env)\n",
        (
            "import os, subprocess\ndef f():\n    global env\n    env = os.environ.copy()\n"
            "    subprocess.run(['x'], env=env)\n"
        ),
        (
            "import os, subprocess\nenv = None\ndef f():\n    global env\n    env = os.environ.copy()\n"
            "    subprocess.run(['x'], env=env)\n"
        ),
        (
            "import os, subprocess\ndef f():\n    env = os.environ.copy()\n    def g():\n        nonlocal env\n"
            "        env = {}\n    subprocess.run(['x'], env=env)\n"
        ),
        "import os\nenv = os.environ.copy()\n",
        "import os\nenv = os.environ.copy()\nenv['A'] = '1'\n",
        "import os\nenv, other = os.environ.copy(), 1\n",
        "import os, subprocess\nenv = os.environ.copy()\nsubprocess.run(['x'], env={**env})\n",
        "import os\ncopies = [os.environ.copy()]\n",
    ],
)
def test_a_copy_that_is_not_bound_once_or_never_handed_on_blocks_the_table(source: str) -> None:
    assert unseen("a.py", source)


def test_a_copy_in_another_function_does_not_vouch_for_a_copy_with_the_same_name() -> None:
    source = (
        "import os, subprocess\n\n\ndef a():\n    env = os.environ.copy()\n    subprocess.run(['x'], env=env)\n\n\n"
        "def b():\n    env = os.environ.copy()\n    return env\n"
    )
    assert [at for at, _ in unseen("a.py", source)] == [10]


@pytest.mark.parametrize(
    "source",
    [
        'import importlib\nimportlib.import_module("os").environ["A"]\n',
        'from importlib import import_module\nimport_module("posix")\n',
        'import importlib as il\nil.import_module("nt")\n',
        '__import__("os").environ\n',
        '__import__("os.path")\n',
        'import sys\nsys.modules["os"].environ\n',
        'import sys\nsys.modules.get("posix")\n',
        'import sys\nsys.modules.pop("nt")\n',
        "import posix\nposix.environ\n",
        "import nt\nx = nt.environ\n",
        "from posix import environ\nx = environ.copy()\n",
    ],
)
def test_another_way_to_reach_the_os_module_blocks_the_table(source: str) -> None:
    assert unseen("a.py", source)


def test_posix_and_nt_environ_with_a_literal_name_are_reads() -> None:
    assert names("a.py", 'import posix\nposix.environ[b"A"]\n') == ["A"]
    assert names("a.py", 'from nt import environ\nenviron["B"]\n') == ["B"]


@pytest.mark.parametrize(
    "source",
    [
        'import importlib\nimportlib.import_module("json")\nimportlib.import_module(name)\n',
        'import sys\nsys.modules["json"]\nsys.modules.get("json")\n',
    ],
)
def test_other_modules_by_name_are_fine(source: str) -> None:
    assert read("a.py", source) == EnvReads()


JS_COPIES = [
    'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\nspawn("x", [], { env });\n',
    (
        'import { spawn, execFile } from "node:child_process"; const env = { ...process.env, A: "1" };\n'
        'spawn("x", [], { env: env });\n'
    ),
    (
        'import { spawn, execFile } from "node:child_process"; let childEnv = { ...process.env };\n'
        'childEnv.PATH = "x";\nchildEnv["B"] = "y";\ndelete childEnv.C;\nexecFile("x", { env: childEnv, cwd });\n'
    ),
    (
        'import { spawn, execFile } from "node:child_process"; const env: Record<string, string | undefined> = { '
        '...process.env };\nspawn("x", { env });\n'
    ),
    (
        'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\nenv.A = "1";\n'
        'spawn("x", { cwd, env }, cb);\nspawn("y", { env });\n'
    ),
    (
        'import { spawn, execFile } from "node:child_process"; var env = { ...globalThis.process.env };\n'
        'spawn("x", { env });\n'
    ),
]


@pytest.mark.parametrize("source", JS_COPIES)
def test_a_copy_of_process_env_used_only_for_writes_and_as_a_childs_env_is_a_hand_off(source: str) -> None:
    assert names("a.ts", source) == []


@pytest.mark.parametrize(
    ("source", "line"),
    [
        (
            (
                'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\n'
                'spawn("x", { env });\nconsole.log(env.A);\n'
            ),
            3,
        ),
        (
            (
                'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\n'
                'spawn("x", { env });\nconst a = env["A"];\n'
            ),
            3,
        ),
        (
            (
                'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\n'
                'spawn("x", { env });\nreturn env;\n'
            ),
            3,
        ),
        (
            (
                'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\n'
                'spawn("x", { env });\nf(env);\n'
            ),
            3,
        ),
        (
            (
                'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\n'
                'spawn("x", { env });\nObject.keys(env);\n'
            ),
            3,
        ),
        (
            (
                'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\n'
                'spawn("x", { env });\nenv.A += "x";\n'
            ),
            3,
        ),
        (
            (
                'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\n'
                'spawn("x", { env });\nconst { A } = env;\n'
            ),
            3,
        ),
        (
            (
                'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\n'
                'spawn("x", { env });\nconst x = `${env}`;\n'
            ),
            3,
        ),
        (
            (
                'import { spawn, execFile } from "node:child_process"; const base = { ...process.env };\n'
                'spawn("x", { env: base });\nlog(base);\n'
            ),
            3,
        ),
    ],
)
def test_any_other_use_of_a_copy_in_javascript_blocks_the_table_at_that_line(source: str, line: int) -> None:
    assert line in [at for at, _ in unseen("a.ts", source)]


@pytest.mark.parametrize(
    "source",
    [
        "const env = { ...process.env };\n",
        'const env = { ...process.env };\nenv.A = "1";\n',
        (
            'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\n'
            'const env2 = { ...process.env };\nspawn("x", { env });\n'
        ),
        (
            'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\n'
            'function f() { const env = {}; }\nspawn("x", { env });\n'
        ),
        "const env = { ...process.env };\nconst f = ({ env }) => 1;\n",
        (
            'import { spawn, execFile } from "node:child_process"; const env = { ...process.env };\n'
            'function g({ env }) { return env; }\nspawn("x", { env });\n'
        ),
        'import { spawn, execFile } from "node:child_process"; x = { ...process.env };\nspawn("y", { env: x });\n',
        (
            'import { spawn, execFile } from "node:child_process"; const a = 1\nb = { ...process.env };\n'
            'spawn("y", { env: b });\n'
        ),
    ],
)
def test_a_copy_that_is_declared_twice_or_never_handed_on_blocks_the_table_in_javascript(source: str) -> None:
    assert unseen("a.ts", source)


# ── JavaScript and TypeScript: other ways to reach process or import.meta ─


@pytest.mark.parametrize(
    "source",
    [
        'globalThis["process"].env.A;\n',
        'global["process"];\n',
        'global?.["process"].env;\n',
        'window["process"];\n',
        "globalThis[name];\n",
        'globalThis["pro" + "cess"];\n',
        'globalThis["Bun"].env.A;\n',
        'import.meta["env"].A;\n',
        'import.meta?.["env"];\n',
        "import.meta[key];\n",
    ],
)
def test_a_process_or_import_meta_env_reached_by_an_index_blocks_the_table(source: str) -> None:
    assert unseen("a.ts", source + "// env\n")


def test_indexing_a_global_by_another_name_is_fine() -> None:
    assert (
        names(
            "a.ts", 'window["dataLayer"].push(1);\nglobalThis["fetch"];\nwindow[name];\nimport.meta["url"];\n// env\n'
        )
        == []
    )


PY_STARTERS = [
    "import subprocess\nsubprocess.run(['x'], env=os.environ)\n",
    "import subprocess\nsubprocess.Popen(['x'], env=os.environ)\n",
    "import subprocess\nsubprocess.call(['x'], env=os.environ)\n",
    "import subprocess\nsubprocess.check_call(['x'], env=os.environ)\n",
    "import subprocess\nsubprocess.check_output(['x'], env=os.environ)\n",
    "import subprocess as sp\nsp.run(['x'], env=os.environ)\n",
    "from subprocess import run as go\ngo(['x'], env=os.environ)\n",
    "import asyncio\nasyncio.create_subprocess_exec('x', env=os.environ)\n",
    "import asyncio\nasyncio.create_subprocess_shell('x', env=os.environ)\n",
    "os.execve('x', [], os.environ)\n",
    "os.execvpe('x', [], os.environ)\n",
    "os.execle('x', 'a', 'b', os.environ)\n",
    "os.execlpe('x', 'a', os.environ)\n",
    "os.spawnve(os.P_WAIT, 'x', [], os.environ)\n",
    "os.spawnvpe(os.P_WAIT, 'x', [], os.environ)\n",
    "os.spawnle(os.P_WAIT, 'x', 'a', os.environ)\n",
    "os.spawnlpe(os.P_WAIT, 'x', 'a', os.environ)\n",
    "os.posix_spawn('x', [], env=os.environ)\n",
    "os.posix_spawnp('x', [], os.environ)\n",
    "from os import execve\nexecve('x', [], os.environ)\n",
    "import subprocess\nenv = os.environ.copy()\nsubprocess.run(['x'], env=env)\n",
    "import subprocess\nsubprocess.run(['x'], env={**os.environ, 'A': '1'})\n",
    "import subprocess\nsubprocess.run(['x'], env=dict(os.environ))\n",
    "env = os.environ.copy()\nos.execve('x', [], env)\n",
]


@pytest.mark.parametrize("source", PY_STARTERS)
def test_the_environment_given_to_a_function_that_starts_a_process_is_a_hand_off(source: str) -> None:
    assert names("a.py", "import os\n" + source) == []


PY_NOT_STARTERS = [
    "f(env=os.environ)\n",
    "Config(env=os.environ)\n",
    "import subprocess\nenv = os.environ.copy()\nf(env=env)\n",
    "import subprocess\nsubprocess.getoutput(os.environ)\n",
    "os.execve(os.environ, [], {})\n",
    "os.execve('x', os.environ, [])\n",
    "os.execle(os.environ, 'a')\n",
    "def run(*a, env): ...\nrun(['x'], env=os.environ)\n",
    "import mine\nmine.run(['x'], env=os.environ)\n",
    "from mine import run\nrun(['x'], env=os.environ)\n",
    "env = os.environ.copy()\nConfig(env=env)\n",
    "import subprocess\nclass C:\n    def run(self):\n        self.run(env=os.environ)\n",
]


@pytest.mark.parametrize("source", PY_NOT_STARTERS)
def test_the_environment_given_to_any_other_callee_blocks_the_table(source: str) -> None:
    assert unseen("a.py", "import os\n" + source)


@pytest.mark.parametrize(
    "source",
    [
        "def test(mocker):\n    mocker.patch.dict(os.environ, {'A': '1'})\n",
        "def test(mocker):\n    mocker.patch.dict(os.environ, {'A': '1'}, clear=True)\n",
        "def test(self):\n    self.mocker.patch.dict(os.environ, A='1')\n",
        "def test(m):\n    with m.patch.dict(os.environ, {}):\n        pass\n",
    ],
)
def test_patching_the_environment_through_any_receiver_is_a_write(source: str) -> None:
    assert names("a.py", "import os\n" + source) == []


def test_patch_dict_of_another_dictionary_with_the_environment_still_blocks() -> None:
    assert unseen("a.py", "import os\nmocker.patch.dict(other, os.environ)\n")[0][0] == 2


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('import os\nos.path.expandvars("$A/${B}")\n', ["A", "B"]),
        ('import os\nos.path.expandvars("%C%/$D_E")\n', ["C", "D_E"]),
        ('from os.path import expandvars\nexpandvars("${HOME_DIR}/x")\n', ["HOME_DIR"]),
        ('import os\nos.path.expandvars(b"$A")\n', ["A"]),
        ('import ntpath\nntpath.expandvars("%USERPROFILE%")\n', ["USERPROFILE"]),
        ('import posixpath as pp\npp.expandvars("$A")\n', ["A"]),
        ('from os import path\npath.expandvars("$A")\n', ["A"]),
        ('import os\nos.path.expandvars("no variables, 50%")\n', []),
    ],
)
def test_the_names_in_a_literal_expandvars_are_variables_it_reads(source: str, expected: list[str]) -> None:
    assert names("a.py", source) == expected


@pytest.mark.parametrize(
    "source",
    [
        "import os\nos.path.expandvars(path)\n",
        "import os\nos.path.expandvars(f'${name}')\n",
        "import os\nos.path.expandvars('$A' + suffix)\n",
        "import os\nos.path.expandvars()\n",
        "import os\nlist(map(os.path.expandvars, paths))\n",
        "from os.path import expandvars\nx = expandvars\n",
    ],
)
def test_an_expandvars_that_is_not_a_literal_blocks_the_table(source: str) -> None:
    assert unseen("a.py", source)


@pytest.mark.parametrize(
    "source",
    ["import dynaconf\n", "from dynaconf import Dynaconf\nsettings = Dynaconf()\n", "from dynaconf.utils import x\n"],
)
def test_dynaconf_blocks_the_table(source: str) -> None:
    found = unseen("a.py", source)
    assert "imports dynaconf" in found[0][1]


JS_STARTERS = [
    'import { spawn } from "node:child_process";\nspawn("x", [], { env: process.env });',
    'import { spawnSync } from "child_process";\nspawnSync("x", { env: { ...process.env, A: "1" } });',
    (
        'import { exec, execSync, execFile, execFileSync, fork } from "child_process";\n'
        'exec("x", { env: process.env });\nexecSync("x", { env: process.env });\n'
        'execFile("x", [], { env: process.env });\nexecFileSync("x", { env: process.env });\n'
        'fork("m", [], { env: process.env });'
    ),
    'import * as cp from "node:child_process";\ncp.spawn("x", { env: process.env });',
    'import cp from "child_process";\ncp.execSync("x", { env: process.env });',
    'const cp = require("child_process");\ncp.spawn("x", { env: process.env });',
    'const { spawn: run } = require("node:child_process");\nrun("x", { env: process.env });',
    'const { exec } = require("child_process");\nexec("x", { env: process.env });',
    (
        'import { execa, execaSync } from "execa";\nawait execa("x", [], { env: process.env });\n'
        'execaSync("x", { env: process.env });'
    ),
    'import execa from "execa";\nawait execa("x", { env: process.env });',
    'const { execa } = require("execa");\nexeca("x", { env: process.env });',
    'Bun.spawn(["x"], { env: process.env });',
    'Bun.spawnSync({ cmd: ["x"], env: { ...process.env, A: "1" } });',
    'const env = { ...process.env };\nimport { spawn } from "child_process";\nspawn("x", { env });',
    'import { spawn } from "child_process";\nconst env = { ...process.env };\nspawn("x", [], { cwd, env: env });',
]


@pytest.mark.parametrize("source", JS_STARTERS)
def test_the_environment_given_to_a_function_that_starts_a_process_is_a_hand_off_in_javascript(source: str) -> None:
    assert names("a.ts", source) == []


JS_NOT_STARTERS = [
    "new Config({ env: process.env });",
    "const c = new Config({ env: process.env });",
    'spawn("x", { env: process.env });',
    'import { spawn } from "./mine";\nspawn("x", { env: process.env });',
    'import { spawn } from "child_process";\nother.spawn("x", { env: process.env });',
    'import { spawn } from "child_process";\nspawn.call(null, "x", { env: process.env });',
    'import { spawn } from "child_process";\nlog(spawn, { env: process.env });',
    'import { kill } from "child_process";\nkill("x", { env: process.env });',
    'import cp from "child_process";\ncp.kill({ env: process.env });',
    'import { spawn } from "child_process";\nconst env = { ...process.env };\nconfigure({ env });',
    'import { spawn } from "child_process";\nconst env = { ...process.env };\nconst f = spawn(({ env }) => 1);',
    'import { execa } from "other";\nexeca("x", { env: process.env });',
    "foo.Bun.spawn({ env: process.env });",
    'new Config({ env: { ...process.env, A: "1" } });',
    'import { spawn } from "child_process";\nconst base = { ...process.env };\nnew Config({ env: base });',
    "Bun.file({ env: process.env });",
]


@pytest.mark.parametrize("source", JS_NOT_STARTERS)
def test_the_environment_given_to_any_other_callee_blocks_the_table_in_javascript(source: str) -> None:
    assert unseen("a.ts", source)


def test_the_parse_limit_counts_python_characters_not_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    source = "import os\nos.getenv('API_KEY')\n# " + "é" * 50 + "\n"
    monkeypatch.setattr(code_paths, "MAX_PARSE_SIZE", len(source))
    assert len(source.encode()) > len(source)
    assert env_reads("app.py", source.encode()).names == {"API_KEY"}
    monkeypatch.setattr(code_paths, "MAX_PARSE_SIZE", len(source) - 1)
    assert env_reads("app.py", source.encode()).unseen == ((1, "could not be parsed as Python (SourceTooLarge)"),)
