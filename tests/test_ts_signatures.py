"""TypeScript declaration signatures: the whole header on one line, from the real helper.

``symbol_resolve`` shows a declaration's ``signature``. For a class, a variable
and a function it is the header (``signature_max`` characters at most, cut with
``" …"``, no decorators, no comments), as the Python side builds it.
"""

from __future__ import annotations

import dataclasses

import pytest
from bun_env import bun_binary

from stack_intel import ts_bridge, ts_facts

SIGNATURE_MAX = ts_facts.SIGNATURE_MAX

LONG_PARAMS = ", ".join(f"parameter{n}: Map<string, number>" for n in range(12))

SOURCES = {
    "frontend/functions.ts": """\
export async function load<T extends object, K = keyof T>(
  source: Source<T>,
  keys: K[],
): Promise<Pick<T, K & keyof T>> {
  return source.get(keys);
}

export function pick<T>(
  // where it comes from
  source: T, /* inline */
  key: string, // the field
): string {
  return String(source[key]);
}

export function open(url: string = "http://example.test/a", /* mode */ mode = 'r'): void {}

export function wide(
"""
    + "\n".join(f"  parameter{n}: Map<string, number>," for n in range(12))
    + """
): void {}
""",
    "frontend/classes.ts": """\
@Component({ selector: "box" })
export class Box<T extends object, U = string>
  extends Base<T>
  implements Shape, Disposable // marker
{
  size = 1;
}

export abstract class Plain {}
""",
    "frontend/variables.tsx": """\
export const fetchPage = async <T extends Row>(
  url: string,
  options: { retries?: number; signal?: AbortSignal } = {},
): Promise<Page<T>> => {
  return get(url, options);
};

const Page = (props: PageProps): ReactNode => <main>{props.children}</main>;
export default Page;

export const DEFAULTS: Readonly<Settings> = {
  retries: 3,
  timeout: 1000,
  label: "a fairly long label that pushes the object value past its cut",
  nested: { a: 1 },
};

export const legacy = function named(a: number): number {
  return a;
};

export const handler: Handler = (event) => {
  event.stop();
};

const compose = ((a: number) => a + 1) as Step;
const LIMIT = 10;
const { first, second }: Pair = pair;
let counter: number;
let a = 1, b: string = "x";
export const withComment = {
  // why
  run: 1, /* how */
};
export const shaped: Record<string, number> = { a: 1, b: 2 };
export /* c */ const prefixed = 1;
const spaced /* c */ : number = 1;
""",
    "frontend/jsdoc.js": """\
/** @type {Record<string, number>} */
const m = { a: 1 };
/** @type {number} */
export let n = 5;
const q = 1, /** @type {string} */ r = "x";
/** @type {Array<number>} */
const [aa, bb] = pair;
""",
    "frontend/tokens.ts": """\
export function s1(url = "http://x", re = /,\\s*\\)/, t = `a, )`, c = '// not a comment', e = "( a , )"): void {}
export const v5 = [ "x , ]", `( y )`, /[ (]\\s+/g , ];
export const v6 = `a ${ "b , )" } c ${ x /* cm */ } d , )`;
export const v7 = foo( "a  ,  )", /* z */ 1 , );
export const v8 = "a     b";
export const v9 = tag`x  , ) // y`;
export const v10 = /a  b/;
export const v11 = [1,,];
export const v12 = [,];
export const v13 = `two
lines`;
export const v14 = {
  a: 1
  } satisfies { a: number
  b?: string };
export const v15 = (): void => {
  first()
  second()
};
export const v16: {
  module: ModuleId
  children: React.ReactNode
} = make();
export const v17: {
  a: { x: string }
  b: Item[]
  c: Y
} = make();
export const v18 = wrap(() => {
  const k = tgt[key]
  return k
});
export @dec2 class Dec2 {}
""",
    "frontend/cut.tsx": "export function emoji(\n"
    + ",\n".join(f"  p{n}: '😀😀😀'" for n in range(40))
    + "\n): void {}\n"
    + 'export const emojiValue = [ "'
    + "😀" * 75
    + '", 1, 2 ];\n'
    + "".join(
        f"""export const jsx{n} = render(
  <>
    <Label htmlFor="payee{"x" * n}">Payee</Label>
    <Input id="payee" />
    <Input id="amount" />
  </>,
);
"""
        for n in range(8)
    ),
    "frontend/window.ts": "export const w1 = [/*"
    + "c" * 3000
    + "*/ 1];\nexport const w2 = ["
    + " " * 2045
    + '"😀", 1];\n',
}


@pytest.fixture(scope="module", params=["node", "bun"])
def signatures(
    request: pytest.FixtureRequest,
    typescript_toolchain: ts_bridge.Toolchain,
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, dict[str, str]]:
    toolchain = typescript_toolchain
    if request.param != toolchain.runtime_kind:
        if request.param == "node":
            pytest.skip("this job has no Node.js")
        toolchain = dataclasses.replace(toolchain, runtime=bun_binary(), runtime_kind="bun")
    root = tmp_path_factory.mktemp("signatures")
    for rel, source in SOURCES.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(source, encoding="utf-8", newline="")
    response = ts_bridge.run_helper(
        toolchain,
        "facts",
        {"files": [str(root / rel) for rel in SOURCES], "snippet_max": 500, "signature_max": SIGNATURE_MAX},
        timeout_s=ts_bridge.FACTS_TIMEOUT_S,
    )
    entries = {entry["path"]: entry for entry in response["files"]}
    result: dict[str, dict[str, str]] = {}
    for rel in SOURCES:
        entry = entries[str(root / rel)]
        assert (entry["status"], entry["syntax_errors"]) == ("ok", 0), rel
        result[rel] = {decl["name"]: decl["signature"] for decl in entry["decls"]}
    return result


def test_generic_function_header_keeps_type_parameters_and_return_type(signatures: dict[str, dict[str, str]]) -> None:
    assert signatures["frontend/functions.ts"]["load"] == (
        "export async function load<T extends object, K = keyof T>(source: Source<T>, keys: K[]): "
        "Promise<Pick<T, K & keyof T>>"
    )


def test_comments_in_a_header_are_dropped_and_strings_are_kept(signatures: dict[str, dict[str, str]]) -> None:
    functions = signatures["frontend/functions.ts"]
    assert functions["pick"] == "export function pick<T>(source: T, key: string): string"
    assert functions["open"] == "export function open(url: string = \"http://example.test/a\", mode = 'r'): void"


def test_class_header_has_type_parameters_extends_and_implements_but_no_decorator_or_comment(
    signatures: dict[str, dict[str, str]],
) -> None:
    classes = signatures["frontend/classes.ts"]
    assert (
        classes["Box"] == "export class Box<T extends object, U = string> extends Base<T> implements Shape, Disposable"
    )
    assert classes["Plain"] == "export abstract class Plain"


def test_signature_is_capped_with_an_ellipsis(signatures: dict[str, dict[str, str]]) -> None:
    wide = signatures["frontend/functions.ts"]["wide"]
    assert SIGNATURE_MAX - 2 <= len(wide) <= SIGNATURE_MAX
    assert wide.startswith("export function wide(parameter0: Map<string, number>, parameter1:")
    assert wide.endswith(" …")
    assert not wide.endswith("  …")


def test_arrow_function_const_header_runs_through_parameters_and_return_type(
    signatures: dict[str, dict[str, str]],
) -> None:
    assert signatures["frontend/variables.tsx"]["fetchPage"] == (
        "export const fetchPage = async <T extends Row>(url: string, "
        "options: { retries?: number; signal?: AbortSignal } = {}): Promise<Page<T>> =>"
    )


def test_arrow_function_exported_by_default_has_the_full_header(signatures: dict[str, dict[str, str]]) -> None:
    assert signatures["frontend/variables.tsx"]["Page"] == "const Page = (props: PageProps): ReactNode =>"


def test_function_expression_header_stops_at_the_body(signatures: dict[str, dict[str, str]]) -> None:
    assert signatures["frontend/variables.tsx"]["legacy"] == "export const legacy = function named(a: number): number"


def test_annotated_arrow_keeps_the_declarator_annotation(signatures: dict[str, dict[str, str]]) -> None:
    assert signatures["frontend/variables.tsx"]["handler"] == "export const handler: Handler = (event) =>"


def test_typed_const_value_is_cut_at_eighty_characters(signatures: dict[str, dict[str, str]]) -> None:
    header = signatures["frontend/variables.tsx"]["DEFAULTS"]
    head, _, value = header.partition(" = ")
    assert head == "export const DEFAULTS: Readonly<Settings>"
    assert value.startswith("{ retries: 3, timeout: 1000, label: ")
    assert len(value) == 80
    assert value.endswith(" …")


def test_short_values_and_patterns_are_kept_whole(signatures: dict[str, dict[str, str]]) -> None:
    variables = signatures["frontend/variables.tsx"]
    assert variables["compose"] == "const compose = ((a: number) => a + 1) as Step"
    assert variables["LIMIT"] == "const LIMIT = 10"
    assert variables["first"] == variables["second"] == "const { first, second }: Pair = pair"
    assert variables["counter"] == "let counter: number"
    assert (variables["a"], variables["b"]) == ("let a = 1", 'let b: string = "x"')
    assert variables["shaped"] == "export const shaped: Record<string, number> = { a: 1, b: 2 }"


def test_comments_in_a_value_are_dropped(signatures: dict[str, dict[str, str]]) -> None:
    assert signatures["frontend/variables.tsx"]["withComment"] == "export const withComment = { run: 1 }"


def test_javascript_type_comment_does_not_hide_the_declarator(signatures: dict[str, dict[str, str]]) -> None:
    jsdoc = signatures["frontend/jsdoc.js"]
    assert jsdoc["m"] == "const m = { a: 1 }"
    assert jsdoc["n"] == "export let n = 5"
    assert (jsdoc["q"], jsdoc["r"]) == ("const q = 1", 'const r = "x"')
    assert jsdoc["aa"] == jsdoc["bb"] == "const [aa, bb] = pair"


def test_comments_in_a_variable_prefix_and_before_a_colon_are_dropped(signatures: dict[str, dict[str, str]]) -> None:
    variables = signatures["frontend/variables.tsx"]
    assert variables["prefixed"] == "export const prefixed = 1"
    assert variables["spaced"] == "const spaced: number = 1"


def test_a_decorator_after_export_is_not_in_the_header(signatures: dict[str, dict[str, str]]) -> None:
    assert signatures["frontend/tokens.ts"]["Dec2"] == "export class Dec2"


def test_text_inside_strings_templates_and_regexes_is_kept_as_written(signatures: dict[str, dict[str, str]]) -> None:
    tokens = signatures["frontend/tokens.ts"]
    assert tokens["s1"] == (
        "export function s1(url = \"http://x\", re = /,\\s*\\)/, t = `a, )`, c = '// not a comment', "
        'e = "( a , )"): void'
    )
    assert tokens["v5"] == 'export const v5 = ["x , ]", `( y )`, /[ (]\\s+/g]'
    assert tokens["v6"] == 'export const v6 = `a ${ "b , )" } c ${ x } d , )`'
    assert tokens["v7"] == 'export const v7 = foo("a  ,  )", 1)'
    assert tokens["v8"] == 'export const v8 = "a     b"'
    assert tokens["v9"] == "export const v9 = tag`x  , ) // y`"
    assert tokens["v10"] == "export const v10 = /a  b/"


def test_array_holes_keep_their_commas(signatures: dict[str, dict[str, str]]) -> None:
    tokens = signatures["frontend/tokens.ts"]
    assert (tokens["v11"], tokens["v12"]) == ("export const v11 = [1,,]", "export const v12 = [,]")


def test_a_template_with_a_line_break_stays_on_one_line(signatures: dict[str, dict[str, str]]) -> None:
    assert signatures["frontend/tokens.ts"]["v13"] == "export const v13 = `two lines`"


def test_members_and_statements_a_newline_separates_get_a_semicolon(signatures: dict[str, dict[str, str]]) -> None:
    tokens = signatures["frontend/tokens.ts"]
    assert tokens["v14"] == "export const v14 = { a: 1 } satisfies { a: number; b?: string }"
    assert tokens["v15"] == "export const v15 = (): void =>"
    assert tokens["v16"] == "export const v16: { module: ModuleId; children: React.ReactNode } = make()"


def test_the_semicolon_goes_after_the_whole_member(signatures: dict[str, dict[str, str]]) -> None:
    tokens = signatures["frontend/tokens.ts"]
    assert tokens["v17"] == "export const v17: { a: { x: string }; b: Item[]; c: Y } = make()"
    assert tokens["v18"] == "export const v18 = wrap(() => { const k = tgt[key]; return k })"


def test_a_value_longer_than_the_read_window_ends_cleanly(signatures: dict[str, dict[str, str]]) -> None:
    window = signatures["frontend/window.ts"]
    assert window["w1"] == "export const w1 = …"
    assert window["w2"].startswith('export const w2 = ["')
    assert window["w2"].endswith(" …")
    assert "\ufffd" not in window["w2"]


def test_a_header_cut_early_counts_code_points_and_ends_with_an_ellipsis(signatures: dict[str, dict[str, str]]) -> None:
    cut = signatures["frontend/cut.tsx"]
    header = cut["emoji"]
    assert len(header) == SIGNATURE_MAX
    assert header.endswith(" …")
    value = cut["emojiValue"].partition(" = ")[2]
    assert len(value) == 80
    assert value.startswith('["😀😀')
    assert value.endswith(" …")


def test_a_jsx_value_cut_at_eighty_characters_ends_with_an_ellipsis(signatures: dict[str, dict[str, str]]) -> None:
    """Whitespace text between elements lands at every offset, so one value ends on it."""
    for n in range(8):
        value = signatures["frontend/cut.tsx"][f"jsx{n}"].partition(" = ")[2]
        assert 79 <= len(value) <= 80, n
        assert value.endswith(" …"), n
