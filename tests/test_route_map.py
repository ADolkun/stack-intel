"""Frontend route analysis through the TypeScript helper, and routes JSON v2.

Each fixture is a ``{frontend-relative path: source}`` tree written under
``tmp_path/frontend``. Trees are batched (one helper process per tree) and
each behaviour is a named case. Backend routes are synthetic
``LiveRoute`` lists.
"""

from __future__ import annotations

import ast
import io
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from functools import cache
from itertools import product
from pathlib import Path
from typing import Any, NamedTuple, Never, Unpack, cast

import pytest
from fixture_repo import BACKEND_ONLY_CONFIG, DOCS_ONLY_CONFIG, MINIMAL_CONFIG, git_init, make_repo
from no_clients_repo import NO_CLIENTS, no_clients_repo
from scaling_check import assert_child_costs_like
from test_dependency_resolver import FakeResolver, FakeSources
from typing_extensions import TypedDict

from stack_intel import cli, include_model, route_map, ts_bridge, verify
from stack_intel.backend_model import BackendModel, CapturedEndpoint, Library, LiveRoute, Located, RouteKind
from stack_intel.code_paths import TS_SUFFIXES, iter_source_files, split_source_lines
from stack_intel.config import CLIENTS_FIX, ClientKind, ClientSpec, FrontendConfig, parse_config
from stack_intel.dependency_resolver import DependencyResolver
from stack_intel.problems import Problem, diagnostic, limitation

pytestmark = pytest.mark.usefixtures("module_git")

API_CLIENTS_CONFIG = """
[[frontend.clients]]
kind = "call"
module = "frontend/lib/api.ts"
export = "apiFetch"

[[frontend.clients]]
kind = "call"
module = "frontend/lib/api.ts"
export = "apiJson"

[[frontend.clients]]
kind = "call"
module = "frontend/lib/api.ts"
export = "apiJsonOr204"
"""
CLIENTS_CONFIG = (
    API_CLIENTS_CONFIG
    + """
[[frontend.clients]]
kind = "options"
module = "frontend/lib/utils/download-export.ts"
export = "downloadExport"
"""
)
CONFIG = parse_config(MINIMAL_CONFIG + CLIENTS_CONFIG)
FRONTEND = CONFIG.require_frontend()

TSCONFIG = json.dumps(
    {
        "compilerOptions": {
            "jsx": "react-jsx",
            "module": "esnext",
            "moduleResolution": "bundler",
            "allowJs": True,
            "paths": {"@/*": ["./*"]},
        }
    }
)
CLIENTS_TS = """\
export async function apiFetch(path: string, init?: RequestInit): Promise<Response> {
  return fetch(path, init);
}
async function apiJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await apiFetch(path, init);
  return (await res.json()) as T;
}
async function apiJsonOr204<T>(path: string, init?: RequestInit): Promise<T | null> {
  const res = await apiFetch(path, init);
  return res.status === 204 ? null : ((await res.json()) as T);
}
type X = { id: string };
"""
DOWNLOAD_TS = """\
import { apiFetch } from "@/lib/api";
export interface DownloadExportOptions { url: string; fallbackFilename?: string }
export async function downloadExport(options: DownloadExportOptions): Promise<void> {
  const { url } = options;
  const suffix = "";
  await apiFetch(`${url}${suffix}`);
}
"""


def base_tree(api_body: str = "", **files: str | bytes) -> dict[str, str | bytes]:
    tree: dict[str, str | bytes] = {
        "tsconfig.json": TSCONFIG,
        "lib/api.ts": CLIENTS_TS + api_body,
        "lib/utils/download-export.ts": DOWNLOAD_TS,
    }
    tree.update(files)
    return tree


class Scan:
    """One helper run over a fixture tree, with lookups by file and line."""

    def __init__(self, repo: Path, result: route_map.FrontendScan | route_map.FrontendUnavailable) -> None:
        self.repo = repo
        self.result = result
        assert isinstance(result, route_map.FrontendScan), result
        self.calls = result.calls
        self.problems = result.problems

    def at(self, rel: str, line: int) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["file"] == f"frontend/{rel}" and c["line"] == line]

    def one(self, rel: str, line: int) -> dict[str, Any]:
        found = self.at(rel, line)
        assert len(found) == 1, (rel, line, found, [(c["file"], c["line"]) for c in self.calls])
        return found[0]

    def paths(self, rel: str, line: int) -> list[str]:
        return [render(u) for c in self.at(rel, line) for u in c["urls"]]

    def kinds(self, kind: str) -> list[Problem]:
        return [p for p in self.problems if p.kind == kind]


def render(variant: dict[str, Any]) -> str:
    return "".join(p["text"] if "text" in p else "{" + p["hole"] + ":" + p["expr"] + "}" for p in variant["parts"])


def write_tree(repo: Path, tree: Mapping[str, str | bytes]) -> None:
    git_init(repo)
    for rel, source in tree.items():
        path = repo / "frontend" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(source, bytes):
            path.write_bytes(source)
        else:
            path.write_text(source, encoding="utf-8", newline="")


@pytest.fixture(scope="module")
def scan_tree(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path_factory: pytest.TempPathFactory
) -> Callable[..., Scan]:
    memo: dict[tuple[object, ...], Scan] = {}

    def run(tree: Mapping[str, str], frontend: FrontendConfig = FRONTEND) -> Scan:
        key = (frontend, *sorted(tree.items()))
        if key not in memo:
            repo = tmp_path_factory.mktemp("routes")
            write_tree(repo, tree)
            memo[key] = Scan(repo, route_map.scan_frontend(repo, frontend, typescript_toolchain))
        return memo[key]

    return run


METHODS_API = """
const PATCH_INIT = { method: "PATCH" };
export async function archiveThenGet(id: string) {
  await apiFetch(`/squads/${id}/archive`, {
    method: "POST",
  });
  return apiJson<X>(`/squads/${id}`);
}
export async function shorthandMethod(id: string, method: "PUT" | "PATCH") {
  return apiJson<X>(`/squads/${id}`, { method, body: "{}" });
}
export async function quotedKey(id: string) {
  return apiJson<void>(`/squads/${id}`, { "method": "DELETE" });
}
export async function initVariable(id: string, body: unknown) {
  const init: RequestInit = {
    method: "PATCH",
    body: JSON.stringify(body),
  };
  return apiJson<X>(`/squads/${id}`, init);
}
export async function computedKey(id: string) {
  return apiJson<X>(`/squads/${id}`, { ["method"]: "put" });
}
export async function spreadThenMethod(id: string, base: RequestInit) {
  return apiJson<X>(`/squads/${id}`, { ...base, method: "PUT" });
}
export async function methodThenUnknownSpread(id: string, extra: RequestInit) {
  return apiJson<X>(`/squads/${id}`, { method: "POST", ...extra });
}
export async function methodThenBodyOnlySpread(id: string, reason?: string) {
  return apiJson<X>(`/squads/${id}/cancel`, {
    method: "POST",
    ...(reason == null ? {} : { body: JSON.stringify({ reason }) }),
  });
}
export async function moduleConstInit(id: string) {
  return apiJson<X>(`/squads/${id}`, PATCH_INIT);
}
export async function undefinedInit(id: string) {
  return apiFetch(`/squads/${id}/content`, undefined);
}
export async function uploadUserFile(form: FormData) {
  // apiFetch only auto-sets application/json when the body is a string.
  const res = await apiFetch("/user-files", { method: "POST", body: form });
  return res.json();
}
/* apiJson("/commented-out") is not a call */
"""


def _api_line(snippet: str, body: str = METHODS_API) -> int:
    lines = (CLIENTS_TS + body).split("\n")
    return next(i + 1 for i, line in enumerate(lines) if snippet in line)


@pytest.fixture(scope="module")
def methods(scan_tree: Callable[..., Scan]) -> Scan:
    return scan_tree(base_tree(METHODS_API))


def _method(scan: Scan, snippet: str) -> tuple[str, str]:
    call = scan.one("lib/api.ts", _api_line(snippet))
    return call["method"], call["method_source"]


def test_method_is_not_carried_over_from_an_earlier_post(methods: Scan) -> None:
    assert _method(methods, "apiFetch(`/squads/${id}/archive`") == ("POST", "init")
    assert _method(methods, "return apiJson<X>(`/squads/${id}`);") == ("GET", "default")


def test_method_never_comes_from_a_type_annotation(methods: Scan) -> None:
    assert _method(methods, "{ method, body") == ("UNKNOWN", "unresolved")
    lims = methods.kinds("unresolved_http_method")
    assert [(lim.file, lim.line) for lim in lims if lim.line == _api_line("{ method, body")] == [
        ("frontend/lib/api.ts", _api_line("{ method, body"))
    ]


def test_quoted_and_computed_method_keys(methods: Scan) -> None:
    assert _method(methods, '{ "method": "DELETE" }') == ("DELETE", "init")
    assert _method(methods, '{ ["method"]: "put" }') == ("PUT", "init")


def test_method_from_an_init_object_defined_earlier(methods: Scan) -> None:
    assert _method(methods, "return apiJson<X>(`/squads/${id}`, init);") == ("PATCH", "init")
    assert _method(methods, "PATCH_INIT);") == ("PATCH", "init")


def test_method_with_spreads_in_the_init_object(methods: Scan) -> None:
    assert _method(methods, "{ ...base, method") == ("PUT", "init")
    assert _method(methods, '{ method: "POST", ...extra }') == ("UNKNOWN", "unresolved")
    assert _method(methods, "apiJson<X>(`/squads/${id}/cancel`") == ("POST", "init")


def test_undefined_init_is_the_default_method(methods: Scan) -> None:
    assert _method(methods, "/content`, undefined") == ("GET", "default")


def test_comments_naming_a_client_do_not_move_the_call(methods: Scan) -> None:
    line = _api_line('apiFetch("/user-files"')
    call = methods.one("lib/api.ts", line)
    assert (call["method"], call["function"], methods.paths("lib/api.ts", line)) == (
        "POST",
        "uploadUserFile",
        ["/user-files"],
    )
    assert not [c for c in methods.calls if "commented-out" in json.dumps(c)]


CALLS_API = """
import { AUDIT_BASE, Paths } from "./paths";
import * as P from "./paths";
const SEGMENT = "changes";
const MULTI =
  "/squads/options";
const TYPED = "/typed" satisfies string;
function buildArticlePath(id: string) {
  return `/articles/${id}`;
}
const PATHS = { me: "/me", nested: { deep: "/deep" } } as const;
export async function nestedTemplate(q?: string) {
  return apiJson<X[]>(`/squads${q ? `?${q}` : ""}`);
}
export async function builderArg(id: string) {
  return apiJson<X>(buildArticlePath(id));
}
export async function conditionalArg(mine: boolean) {
  return apiJson<X[]>(mine ? "/squads/mine" : "/squads");
}
export async function memberArg() {
  return apiJson<X>(PATHS.me);
}
export async function nestedMember() {
  return apiJson<X>(PATHS.nested.deep);
}
export async function importedAsConst() {
  return apiJson<X>(`${AUDIT_BASE}/investigation/changes`);
}
export async function namespaceConst() {
  return apiJson<X>(P.AUDIT_BASE + "/x");
}
export async function enumMember() {
  return apiJson<X>(Paths.Health);
}
export async function segmentConst() {
  return apiJson<X>(`/admin/audit/investigation/${SEGMENT}`);
}
export async function multiLineConst() {
  return apiJson<X>(MULTI);
}
export async function satisfiesConst() {
  return apiJson<X>(TYPED);
}
export async function multiLineGeneric() {
  return apiJson<
    Record<string, (string | null)[]>
  >("/subsquads");
}
export const arrowExport = async () => apiJson<X>("/onboarding/status");
const aliasJson = apiJson;
export async function viaAlias() {
  return aliasJson<X>("/admin/audit-logs");
}
export async function optionalCall() {
  return apiFetch?.("/health");
}
export async function nullable() {
  return apiJsonOr204<X>("/maybe");
}
export const arrowLocal = async (id: string) => {
  const url =
    `/subsquads/${id}`;
  return apiJson<X>(url);
};
class Client {
  async ping() {
    return apiJson<X>("/healthz/live");
  }
}
export async function uploadDefined(
  file: File,
): Promise<void> {
  const form = new FormData();
  form.append("file", file);
  await apiFetch("/user-files", { method: "POST", body: form });
}
export function pair() {
  return [apiJson("/first"), apiJson("/second")];
}
export function pairWithUnknown() {
  return [apiJson("/known"), apiJson(MISSING_PATH)];
}
export async function notAPath() {
  return apiJson<X>("relative/path");
}
export async function unknownIdentifier() {
  return apiJson<X>(mysteryVar);
}
const objectWrapper = { get: <T,>(p: string) => apiJson<T>(p) };
export async function viaObjectWrapper() {
  return objectWrapper.get<X>("/appointments/inbox");
}
export const handlers = { load: apiJson };
const HELP = "call apiFetch('/fake') to load";
const TEMPLATE_TEXT = `apiJson("/fake2") or apiJson(FAKE_PATH)`;
const PATTERN = /apiJsonOr204\\("\\/fake3"\\)/;
function buildQuery(params: Record<string, string>): string {
  const s = new URLSearchParams(params).toString();
  return s ? `?${s}` : "";
}
export async function querySuffix(params: Record<string, string>) {
  return apiJson<X>(`/admin/changes${buildQuery(params)}`);
}
const LOOP_A: string = LOOP_B;
const LOOP_B: string = LOOP_A;
export async function constCycle() {
  return apiJson<X>(`/loop/${LOOP_A}`);
}
export async function manyVariants(a: boolean, b: boolean, c: boolean, d: boolean, e: boolean) {
  return apiJson<X>(`/v${a ? "1" : "2"}${b ? "1" : "2"}${c ? "1" : "2"}${d ? "1" : "2"}${e ? "1" : "2"}`);
}
"""
PATHS_TS = """\
export const AUDIT_BASE = "/admin/audit" as const;
export enum Paths { Health = "/healthz/ready" }
"""
SHADOW_TS = """\
function apiJson(path: string) { return path; }
export function localShadow() { return apiJson("/not-a-client"); }
"""


@pytest.fixture(scope="module")
def calls(scan_tree: Callable[..., Scan]) -> Scan:
    return scan_tree(base_tree(CALLS_API, **{"lib/paths.ts": PATHS_TS, "app/shadow.ts": SHADOW_TS}))


def _calls_line(snippet: str) -> int:
    return _api_line(snippet, CALLS_API)


def _paths(scan: Scan, snippet: str) -> list[str]:
    return scan.paths("lib/api.ts", _calls_line(snippet))


def test_arrow_exports_and_class_methods_get_their_own_names(calls: Scan) -> None:
    arrow = calls.one("lib/api.ts", _calls_line("export const arrowExport"))
    assert (arrow["function"], arrow["def_line"]) == ("arrowExport", _calls_line("export const arrowExport"))
    local = calls.one("lib/api.ts", _calls_line("return apiJson<X>(url);"))
    assert local["function"] == "arrowLocal"
    assert _paths(calls, "return apiJson<X>(url);") == ["/subsquads/{param:id}"]
    ping = calls.one("lib/api.ts", _calls_line('"/healthz/live"'))
    assert ping["function"] == "ping"


def test_def_line_is_separate_from_the_call_line(calls: Scan) -> None:
    call = calls.one("lib/api.ts", _calls_line('await apiFetch("/user-files"'))
    assert (call["function"], call["def_line"], call["line"]) == (
        "uploadDefined",
        _calls_line("export async function uploadDefined("),
        _calls_line('await apiFetch("/user-files"'),
    )


def test_a_local_function_with_a_client_name_is_not_a_client(calls: Scan) -> None:
    assert calls.at("app/shadow.ts", 2) == []
    assert not [c for c in calls.calls if "not-a-client" in c["raw"]]


def test_nested_templates_are_evaluated_not_truncated(calls: Scan) -> None:
    assert _paths(calls, "nestedTemplate(q") == []  # the definition line holds no call
    assert _paths(calls, "`/squads${q ?") == ["/squads?{query:q}", "/squads"]


def test_urls_that_are_not_paths_are_diagnostics(calls: Scan) -> None:
    unresolved = calls.kinds("unresolved_frontend_path")
    lines = {p.line for p in unresolved}
    assert _calls_line('"relative/path"') in lines
    assert _calls_line("apiJson<X>(mysteryVar)") in lines
    assert any("mysteryVar" in p.message for p in unresolved)
    assert calls.at("lib/api.ts", _calls_line('"relative/path"')) == []
    assert all(p.is_diagnostic for p in unresolved)


def test_path_constants_of_every_shape(calls: Scan) -> None:
    assert _paths(calls, "/investigation/${SEGMENT}") == ["/admin/audit/investigation/changes"]
    assert _paths(calls, "${AUDIT_BASE}/investigation") == ["/admin/audit/investigation/changes"]
    assert _paths(calls, "P.AUDIT_BASE") == ["/admin/audit/x"]
    assert _paths(calls, "Paths.Health") == ["/healthz/ready"]
    assert _paths(calls, "apiJson<X>(MULTI)") == ["/squads/options"]
    assert _paths(calls, "apiJson<X>(TYPED)") == ["/typed"]
    origin = calls.one("lib/api.ts", _calls_line("apiJson<X>(MULTI)"))["urls"][0]["origin"]
    assert origin == "const"


def test_query_suffix_from_a_helper_is_stripped_not_a_hole(calls: Scan) -> None:
    assert _paths(calls, "/admin/changes${buildQuery") == [
        "/admin/changes?{query:new URLSearchParams(params).toString()}",
        "/admin/changes",
    ]


def test_evaluator_cycles_become_holes_and_variants_are_capped(calls: Scan) -> None:
    assert _paths(calls, "`/loop/${LOOP_A}`") == ["/loop/{param:LOOP_A}"]
    many = _paths(calls, "`/v${a ?")
    assert len(many) == route_map.MAX_URL_VARIANTS
    assert many[0] == "/v11111"
    lims = [p for p in calls.kinds("url_variants_truncated") if p.line == _calls_line("`/v${a ?")]
    assert len(lims) == 1
    assert not lims[0].is_diagnostic


def test_calls_through_helpers_conditionals_generics_optional_chaining_and_aliases(calls: Scan) -> None:
    assert _paths(calls, "buildArticlePath(id))") == ["/articles/{param:id}"]
    assert _paths(calls, 'mine ? "/squads/mine"') == ["/squads/mine", "/squads"]
    assert _paths(calls, "PATHS.me") == ["/me"]
    assert _paths(calls, "PATHS.nested.deep") == ["/deep"]
    generic_call = _calls_line('>("/subsquads")') - 2  # the call starts at `apiJson<`, two lines up
    assert calls.paths("lib/api.ts", generic_call) == ["/subsquads"]
    assert _paths(calls, 'apiFetch?.("/health")') == ["/health"]
    assert _paths(calls, 'aliasJson<X>("/admin/audit-logs")') == ["/admin/audit-logs"]
    assert calls.one("lib/api.ts", _calls_line('aliasJson<X>("/admin')).get("client") == "apiJson"
    assert _paths(calls, 'apiJsonOr204<X>("/maybe")') == ["/maybe"]


def test_client_definitions_and_pass_throughs_are_not_consumers(calls: Scan) -> None:
    clients_end = CLIENTS_TS.count("\n")
    assert [c for c in calls.calls if c["file"] == "frontend/lib/api.ts" and c["line"] <= clients_end] == []
    assert calls.at("lib/utils/download-export.ts", 6) == []


def test_unreadable_client_uses_are_diagnostics(calls: Scan) -> None:
    unparsed = calls.kinds("unparsed_frontend_callsite")
    assert [(p.line, "client_reference_not_called" in p.message) for p in unparsed] == [
        (_calls_line("export const handlers"), True)
    ]
    wrapper = [p for p in calls.kinds("unresolved_frontend_path") if p.line == _calls_line("objectWrapper = {")]
    assert len(wrapper) == 1
    assert "apiJson<T>(p)" in wrapper[0].message
    assert all(p.file == "frontend/lib/api.ts" for p in unparsed + wrapper)


def test_two_calls_on_one_line_are_both_read(calls: Scan) -> None:
    assert _paths(calls, '[apiJson("/first")') == ["/first", "/second"]
    line = _calls_line('[apiJson("/known")')
    assert _paths(calls, '[apiJson("/known")') == ["/known"]
    assert [p for p in calls.kinds("unresolved_frontend_path") if p.line == line and "MISSING_PATH" in p.message]


def test_client_names_in_strings_templates_and_regexes_are_not_calls(calls: Scan) -> None:
    raws = " ".join(c["raw"] for c in calls.calls)
    assert "/fake" not in raws
    assert "FAKE_PATH" not in raws
    assert not [p for p in calls.problems if "fake" in p.message.lower()]


BUILDERS_API = """
const USAGE_PATH = "/analytics/articles";
export function squadExportUrl(id: string) {
  return `/squads/${id}/export`;
}
export function squadExportWithQuery(id: string, q: string) {
  return `${squadExportUrl(id)}?${q}`;
}
export const appointmentsExportUrl = function (q: string) {
  return `/appointments/export?${q}`;
};
export const arrowBuilder = (id: string) => `/arrow/${id}`;
export function genericBuilder<T>(id: T) {
  return `/generic/${id}`;
}
export function literalTypes(id: string): `/t/${string}` | '{' | 'a;b' {
  return `/t/${id}`;
}
export function overloaded(a: string): string;
export function overloaded(a: string) {
  return `/over/${a}`;
}
export function nestedReturns(id: string) {
  const inner = () => {
    return "/inner";
  };
  return `/outer/${id}`;
}
export function articleUsageExportUrl(fields: string[]): string {
  const qs = new URLSearchParams();
  return `${USAGE_PATH}/export?${qs.toString()}`;
}
export function maybeUrl(flag: boolean): string {
  if (!flag) return "";
  return "/never";
}
function localBuilder(id: string) {
  return `/subsquads/${id}/export`;
}
export { localBuilder as subsquadExportUrl };
export function a1() { return "/a1/export"; } export function a2() { return "/a2/export"; }
export async function usesLocalBuilder(id: string) {
  return apiFetch(localBuilder(id));
}
"""
BUTTONS_TSX = """\
import { downloadExport as dl, downloadExport } from "@/lib/utils/download-export";
import * as api from "@/lib/api";
import { squadExportUrl as fx, squadExportWithQuery, appointmentsExportUrl, subsquadExportUrl, a1, a2, genericBuilder, \
overloaded, nestedReturns, arrowBuilder, maybeUrl, literalTypes } from "@/lib/api";
import { auditChangesExportUrl } from "@/lib/audit/urls";
const SEGMENT = "changes";
const KEYS: Record<string, string> = { k: "v" };
export function Buttons({ id, mine, q }: { id: string; mine: boolean; q: string }) {
  const url = "/articles/export";
  const onA = () => downloadExport({ fallbackFilename: "a.csv", url: "/squads/export" });
  const onB = () => downloadExport({ url, fallbackFilename: "b.csv" });
  const onC = () => downloadExport({ url: mine ? "/squads/mine/export" : "/squads/export" });
  const onD = () => dl({ url: "/subsquads/export" });
  const onE = () => downloadExport({ url: fx(id) });
  const onF = () => downloadExport({ url: api.squadExportUrl(id) });
  const onG = () => downloadExport({ url: squadExportWithQuery(id, q) });
  const onH = () => downloadExport({ url: appointmentsExportUrl(q) });
  const onI = () => downloadExport({ url: subsquadExportUrl(id) });
  const onJ = () => downloadExport({ url: auditChangesExportUrl(q) });
  const onK = () => downloadExport({ url: `/admin/audit/investigation/${SEGMENT}/export` });
  const opts = { url: "/articles/export" };
  const onL = () => downloadExport(opts);
  const onM = () => downloadExport({ url: `/quoted/${KEYS["k"]}/export` });
  const onN = () => downloadExport({ url: genericBuilder<string>(id) });
  const pair = [a1(), a2()];
  const more = [overloaded(id), nestedReturns(id), arrowBuilder(id), maybeUrl(mine), literalTypes(id)];
  return <a href={fx(id)} onClick={onA}>x</a>;
}
function squadExportUrl(id: string) {
  return `/not-api/${id}`;
}
export function Local({ id }: { id: string }) {
  return <a href={squadExportUrl(id)}>local shadow</a>;
}
"""
URLS_TS = """\
export function auditChangesExportUrl(q: string) {
  return `/admin/audit/investigation/changes/export?${q}`;
}
"""
HOOKS_TSX = """\
import { downloadExport } from "@/lib/utils/download-export";
export const useArrowExport = ({ exportPath }: { exportPath: string }) => {
  return () => downloadExport({ url: `/admin/audit/investigation/${exportPath}/export` });
};
export function useConfigExport(config: { exportPath: string }) {
  return () => downloadExport({ url: `/admin/audit/investigation/${config.exportPath}/export` });
}
export function ExportButton({ exportPath }: { exportPath: string }) {
  const go = () => downloadExport({ url: `/admin/audit/investigation/${exportPath}/export` });
  return <button onClick={go}>x</button>;
}
export function useTab({ exportPath }: { exportPath: string }) {
  const suffix = build();
  return () => downloadExport({ url: `/admin/tab/${exportPath}/export${suffix}` });
}
export function plainHelper(segment: string) {
  return () => downloadExport({ url: `/plain/${segment}/export` });
}
const DYNAMIC = pick();
export function Page() {
  useArrowExport({ exportPath: "changes" });
  useConfigExport({ exportPath: "admin-actions" });
  useTab({ exportPath: DYNAMIC });
  useTab({ exportPath: "changes" });
  useTab({ columns: { exportPath: "bogus" }, exportPath: "changes" });
  plainHelper("literal");
  const doc = 'useTab({ exportPath: "invented" })';
  return <ExportButton exportPath="changes" />;
}
export function Prose() {
  return <p>useTab({"{"} exportPath: "prose" {"}"})</p>;
}
"""
WS_TSX = """\
const WS_PATH = "/ws/squads";
// connects to "/ws/commented/heartbeat"
export function sockets(id: string, base: string) {
  const a = new WebSocket(base + "/ws/" + `squads/${id}/heartbeat`);
  const b = new WebSocket(
    `${base}/ws/articles/${
      id
    }/heartbeat`,
  );
  const c = new WebSocket(`${base}${WS_PATH}/${id}`);
  /* const d = new WebSocket("/ws/block-comment"); */
  return [a, b, c];
}
"""
LEGACY_JSX = """\
import { downloadExport } from "@/lib/utils/download-export";
export function Legacy() {
  return <button onClick={() => downloadExport({ url: "/legacy/export" })} />;
}
"""
TEST_FILES = {
    "test/mocks/handlers.ts": (
        'import { squadExportUrl } from "@/lib/api";\n'
        'export const exportMock = () => squadExportUrl("fixture-id");\n'
        'export const ws = () => new WebSocket("/ws/squads/fixture/heartbeat");\n'
    ),
    "app/x/hooks.test.tsx": 'import { useTab } from "./hooks";\nuseTab({ exportPath: "from-a-test" });\n',
    "app/x/__tests__/calls.ts": 'import { apiFetch } from "@/lib/api";\napiFetch(MOCKED);\nconst m = { apiFetch };\n',
}


@pytest.fixture(scope="module")
def frontend(scan_tree: Callable[..., Scan]) -> Scan:
    return scan_tree(
        base_tree(
            BUILDERS_API,
            **{
                "app/x/Buttons.tsx": BUTTONS_TSX,
                "lib/audit/urls.ts": URLS_TS,
                "app/x/hooks.tsx": HOOKS_TSX,
                "app/x/ws.tsx": WS_TSX,
                "app/legacy/Legacy.jsx": LEGACY_JSX,
                **TEST_FILES,
            },
        )
    )


def _buttons_line(snippet: str) -> int:
    return next(i + 1 for i, line in enumerate(BUTTONS_TSX.split("\n")) if snippet in line)


def _button(scan: Scan, snippet: str) -> list[str]:
    return scan.paths("app/x/Buttons.tsx", _buttons_line(snippet))


def test_download_export_option_shapes(frontend: Scan) -> None:
    assert _button(frontend, "const onA") == ["/squads/export"]
    assert _button(frontend, "const onB") == ["/articles/export"]
    assert _button(frontend, "const onC") == ["/squads/mine/export", "/squads/export"]
    assert _button(frontend, "const onD") == ["/subsquads/export"]
    assert _button(frontend, "const onK") == ["/admin/audit/investigation/changes/export"]
    assert _button(frontend, "const onL") == ["/articles/export"]
    assert _button(frontend, "const onM") == ['/quoted/{param:KEYS["k"]}/export']
    kinds = {c["kind"] for c in frontend.at("app/x/Buttons.tsx", _buttons_line("const onD"))}
    assert kinds == {"options"}


def test_builders_through_aliases_namespaces_reexports_and_other_builders(frontend: Scan) -> None:
    def via(snippet: str) -> list[list[str]]:
        return [u["via"] for c in frontend.at("app/x/Buttons.tsx", _buttons_line(snippet)) for u in c["urls"]]

    assert _button(frontend, "const onE") == ["/squads/{param:id}/export"]
    assert via("const onE") == [["squadExportUrl"]]
    assert _button(frontend, "const onF") == ["/squads/{param:id}/export"]
    assert _button(frontend, "const onG") == ["/squads/{param:id}/export?{query:q}"]
    assert via("const onG") == [["squadExportWithQuery", "squadExportUrl"]]
    assert _button(frontend, "const onH") == ["/appointments/export?{query:q}"]
    assert _button(frontend, "const onI") == ["/subsquads/{param:id}/export"]
    assert via("const onI") == [["subsquadExportUrl"]]
    assert _button(frontend, "const onJ") == ["/admin/audit/investigation/changes/export?{query:q}"]
    assert _button(frontend, "const onN") == ["/generic/{param:id}"]
    assert frontend.paths("lib/api.ts", _api_line("apiFetch(localBuilder(id))", BUILDERS_API)) == [
        "/subsquads/{param:id}/export"
    ]


def test_builder_calls_outside_a_client_url_are_consumers(frontend: Scan) -> None:
    pair = frontend.at("app/x/Buttons.tsx", _buttons_line("const pair"))
    assert sorted((c["builder"], render(c["urls"][0]), c["kind"]) for c in pair) == [
        ("a1", "/a1/export", "builder"),
        ("a2", "/a2/export", "builder"),
    ]
    more = frontend.at("app/x/Buttons.tsx", _buttons_line("const more"))
    assert sorted(c["builder"] for c in more) == ["arrowBuilder", "literalTypes", "nestedReturns", "overloaded"]
    assert {render(c["urls"][0]) for c in more} == {
        "/over/{param:id}",
        "/outer/{param:id}",
        "/arrow/{param:id}",
        "/t/{param:id}",
    }
    href = frontend.at("app/x/Buttons.tsx", _buttons_line("<a href={fx(id)}"))
    assert [(c["builder"], c["function"]) for c in href] == [("squadExportUrl", "Buttons")]


def test_non_builders_and_shadowing_locals_are_not_consumers(frontend: Scan) -> None:
    assert frontend.at("app/x/Buttons.tsx", _buttons_line("local shadow")) == []
    assert not [c for c in frontend.calls if c.get("builder") in ("maybeUrl", "articleUsageExportUrl")]
    builders_inside_builders = [
        c for c in frontend.calls if c["file"] == "frontend/lib/api.ts" and c["kind"] == "builder"
    ]
    assert builders_inside_builders == []


def _hooks_line(snippet: str) -> int:
    return next(i + 1 for i, line in enumerate(HOOKS_TSX.split("\n")) if snippet in line)


def _hook(scan: Scan, snippet: str) -> list[tuple[str, str, str]]:
    return [
        (render(u), u["confidence"], u["origin"])
        for c in scan.at("app/x/hooks.tsx", _hooks_line(snippet))
        for u in c["urls"]
    ]


def test_prop_literals_flow_from_call_and_jsx_sites_as_possible(frontend: Scan) -> None:
    assert _hook(frontend, "useArrowExport = ") == []
    assert _hook(frontend, "  return () => downloadExport({ url: `/admin/audit/investigation/${exportPath}") == [
        ("/admin/audit/investigation/changes/export", "possible", "prop_flow")
    ]
    assert _hook(frontend, "${config.exportPath}") == [
        ("/admin/audit/investigation/admin-actions/export", "possible", "prop_flow")
    ]
    assert _hook(frontend, "const go = ") == [("/admin/audit/investigation/changes/export", "possible", "prop_flow")]


def test_non_literal_prop_site_is_a_limitation_and_keeps_the_hole(frontend: Scan) -> None:
    assert _hook(frontend, "/admin/tab/") == [
        ("/admin/tab/changes/export{unknown:build()}", "possible", "prop_flow"),
        ("/admin/tab/{param:exportPath}/export{unknown:build()}", "possible", "prop_flow"),
    ]
    lims = frontend.kinds("unresolved_prop_value")
    assert [(lim.file, lim.line) for lim in lims] == [("frontend/app/x/hooks.tsx", _hooks_line("DYNAMIC });"))]
    assert "exportPath" in lims[0].message
    assert "useTab" in lims[0].message


def test_prop_flow_ignores_nested_keys_strings_jsx_text_and_test_sites(frontend: Scan) -> None:
    texts = {render(u) for c in frontend.at("app/x/hooks.tsx", _hooks_line("/admin/tab/")) for u in c["urls"]}
    assert not any(word in t for t in texts for word in ("bogus", "invented", "prose", "from-a-test"))


def test_only_components_and_hooks_take_prop_flows(frontend: Scan) -> None:
    assert _hook(frontend, "/plain/") == [("/plain/{param:segment}/export", "exact", "literal")]


def test_websocket_strings_in_code_with_concatenation_and_multiline_templates(frontend: Scan) -> None:
    ws = [c for c in frontend.calls if c["kind"] == "websocket" and not c["is_test"]]
    got = sorted((c["line"], render(c["urls"][0]), c["method"]) for c in ws)
    assert got == [
        (4, "/ws/squads/{param:id}/heartbeat", "WS"),
        (6, "/ws/articles/{param:id}/heartbeat", "WS"),
        (10, "/ws/squads/{param:id}", "WS"),
    ]
    assert {c["function"] for c in ws} == {"sockets"}


def test_test_files_use_the_shared_rule_and_jsx_is_scanned(frontend: Scan) -> None:
    tests = [c for c in frontend.calls if c["is_test"]]
    assert {(c["file"], c["kind"]) for c in tests} == {
        ("frontend/test/mocks/handlers.ts", "builder"),
        ("frontend/test/mocks/handlers.ts", "websocket"),
    }
    assert not [p for p in frontend.problems if "__tests__" in (p.file or "")]
    assert frontend.paths("app/legacy/Legacy.jsx", 3) == ["/legacy/export"]


# The clients exported, so other modules import, re-export and destructure them.
EXPORTED_CLIENTS = "export { apiJson, apiJsonOr204 };\n"
RESOLUTION_FILES = {
    "lib/barrel.ts": 'export { apiJson as default } from "@/lib/api";\n',
    "lib/barrel2.ts": 'import { apiJson } from "@/lib/api";\nexport default apiJson;\n',
    "app/default_reexport.ts": (
        'import j from "@/lib/barrel";\nexport async function loadA() { return j("/a/items"); }\n'
    ),
    "app/default_expr.ts": 'import k from "@/lib/barrel2";\nexport async function loadB() { return k("/b/items"); }\n',
    "app/destructure_rename.ts": (
        'import * as api from "@/lib/api";\nconst { apiJson: get } = api;\n'
        'export async function loadC() { return get("/c/items"); }\n'
    ),
    "app/destructure_same.ts": (
        'import * as api from "@/lib/api";\nconst { apiJson } = api;\n'
        'export async function loadC2() { return apiJson("/c2/items"); }\n'
    ),
    "app/element_access.ts": (
        'import * as api from "@/lib/api";\nexport async function loadCC() { return api["apiJson"]("/cc/items"); }\n'
    ),
    "app/dynamic_destructure.ts": (
        'export async function loadC3() {\n  const { apiJson } = await import("@/lib/api");\n'
        '  return apiJson("/c3/items");\n}\n'
    ),
    "app/dynamic_namespace.ts": (
        'export async function loadC4() {\n  const api = await import("@/lib/api");\n'
        '  return api.apiJson("/c4/items");\n}\n'
    ),
    "app/aliased.ts": (
        'import { apiFetch as rawFetch } from "@/lib/api";\nexport const ping = () => rawFetch("/ping");\n'
    ),
    "app/unresolved.ts": 'export async function u(api: any) {\n  return api.apiJson("/u/items");\n}\n',
    "app/external.ts": 'import { apiJson } from "some-package";\nexport const e = () => apiJson("/external");\n',
    "app/keys.ts": (
        'import { apiFetch } from "@/lib/api";\nconst K = "method";\n'
        'export async function delD(id: string) { return apiFetch(`/d/${id}`, { [K]: "DELETE" }); }\n'
        "export async function anyKey(key: string) {\n"
        '  return apiFetch("/d2", { method: "POST", [key]: "DELETE" });\n}\n'
    ),
    "app/nullish.ts": (
        'import { apiJson } from "@/lib/api";\n'
        'export async function getI(path?: string) { return apiJson(path ?? "/i/default"); }\n'
    ),
    "components/Btn.tsx": (
        'import { downloadExport } from "@/lib/utils/download-export";\n'
        'export function ExportBtn({ path = "/a/export" }: { path?: string }) {\n'
        "  return <button onClick={() => downloadExport({ url: path })}>x</button>;\n}\n"
    ),
    "app/page.tsx": (
        'import { ExportBtn } from "@/components/Btn";\n'
        'export function Page() { return <div><ExportBtn /><ExportBtn path="/b/export" /></div>; }\n'
    ),
    "components/Btn2.tsx": (
        'import { downloadExport } from "@/lib/utils/download-export";\n'
        "const memo = <T,>(c: T) => c;\n"
        "declare function observe<T>(c: T): T;\n"
        "export function ExportBtn2({ path }: { path: string }) {\n"
        "  return <button onClick={() => downloadExport({ url: path })}>x</button>;\n}\n"
        "export const Aliased = ExportBtn2;\n"
        "export const Memo2 = memo(ExportBtn2);\n"
        "export const Observed = observe(ExportBtn2);\n"
    ),
    "app/page2.tsx": (
        'import { ExportBtn2, Aliased, Memo2, Observed } from "@/components/Btn2";\n'
        "export function Page2() {\n"
        '  return <div><ExportBtn2 path="/a/export" /><Aliased path="/b/export" /><Memo2 path="/c/export" />'
        '<Observed path="/d/export" /></div>;\n}\n'
    ),
    "app/then_destructure.ts": 'export const f = () => import("@/lib/api").then(({ apiJson }) => apiJson("/n20"));\n',
    "app/then_namespace.ts": 'export const f = () => import("@/lib/api").then((m) => m.apiJson("/n20b"));\n',
    "app/require_ts.ts": 'const { apiJson: g } = require("@/lib/api");\nexport const f = () => g("/n23");\n',
    "app/param_binding.ts": 'export function p({ apiJson }: any) {\n  return apiJson("/pb");\n}\n',
    "components/DefaultBtn.tsx": (
        'import { downloadExport } from "@/lib/utils/download-export";\n'
        "export default function DefaultBtn({ path }: { path: string }) {\n"
        "  return <button onClick={() => downloadExport({ url: path })}>x</button>;\n}\n"
        "export function NamedBtn({ path }: { path: string }) {\n"
        "  return <button onClick={() => downloadExport({ url: path })}>x</button>;\n}\n"
    ),
    "app/default_sites.tsx": (
        'import dynamic from "next/dynamic";\n'
        'import { lazy } from "react";\n'
        'import Renamed from "@/components/DefaultBtn";\n'
        'const DynBtn = dynamic(() => import("@/components/DefaultBtn"));\n'
        'const LazyBtn = lazy(() => import("@/components/DefaultBtn"));\n'
        'const DynNamed = dynamic(() => import("@/components/DefaultBtn").then((mod) => mod.NamedBtn));\n'
        'const DynOpaque = dynamic(() => import("@/components/DefaultBtn").then((mod) => ({ default: '
        "mod.NamedBtn })));\n"
        "export function Sites() {\n"
        '  return <div><Renamed path="/r/export" /><DynBtn path="/d/export" /><LazyBtn path="/l/export" />'
        '<DynNamed path="/n/export" /><DynOpaque path="/o/export" /></div>;\n}\n'
    ),
    "other/styled.tsx": (
        'import styled from "styled-components";\nconst ExportBtn = styled.button``;\n'
        'export function T() { return <ExportBtn path="/zzz" />; }\n'
    ),
    "app/multiline.ts": (
        'import * as api from "@/lib/api";\nexport function g() {\n  return api\n    .apiFetch("/ml");\n}\n'
    ),
    "lib/ws_concat.ts": (
        "declare function getWsBaseUrl(): string;\nexport function open(id: string) {\n"
        '  return new WebSocket(getWsBaseUrl() + "/ws/articles/" + id + "/heartbeat");\n}\n'
    ),
    "lib/ws.ts": (
        "export function connect(id: string) {\n  const url = `/ws/articles/${id}/heartbeat`;\n"
        '  try { return new WebSocket(url); } catch { throw new Error("could not reach /ws/articles"); }\n}\n'
    ),
}


PACKAGE_JSON = json.dumps({"dependencies": {"some-package": "^1.0.0"}})


@pytest.fixture(scope="module")
def resolution(scan_tree: Callable[..., Scan]) -> Scan:
    return scan_tree(base_tree(EXPORTED_CLIENTS, **RESOLUTION_FILES, **{"package.json": PACKAGE_JSON}))


def _line(rel: str, snippet: str) -> int:
    return next(i + 1 for i, line in enumerate(RESOLUTION_FILES[rel].split("\n")) if snippet in line)


def _call(scan: Scan, rel: str, snippet: str) -> dict[str, Any]:
    return scan.one(rel, _line(rel, snippet))


@pytest.mark.parametrize(
    ("rel", "snippet", "path", "callee"),
    [
        ("app/default_reexport.ts", 'j("/a/items")', "/a/items", "j"),
        ("app/default_expr.ts", 'k("/b/items")', "/b/items", "k"),
        ("app/destructure_rename.ts", 'get("/c/items")', "/c/items", "get"),
        ("app/destructure_same.ts", 'apiJson("/c2/items")', "/c2/items", "apiJson"),
        ("app/element_access.ts", '["apiJson"]', "/cc/items", '"apiJson"'),
        ("app/dynamic_destructure.ts", 'apiJson("/c3/items")', "/c3/items", "apiJson"),
        ("app/dynamic_namespace.ts", "api.apiJson", "/c4/items", "apiJson"),
        ("app/aliased.ts", "rawFetch(", "/ping", "rawFetch"),
        ("app/then_destructure.ts", 'apiJson("/n20")', "/n20", "apiJson"),
        ("app/then_namespace.ts", "m.apiJson", "/n20b", "apiJson"),
        ("app/require_ts.ts", 'g("/n23")', "/n23", "g"),
    ],
)
def test_client_calls_through_default_exports_destructuring_element_access_and_dynamic_import(
    resolution: Scan, rel: str, snippet: str, path: str, callee: str
) -> None:
    call = _call(resolution, rel, snippet)
    assert [render(u) for u in call["urls"]] == [path]
    assert call["client"] in ("apiJson", "apiFetch")
    # The callee as written, at its column: a reader can check the call from the line text.
    line = RESOLUTION_FILES[rel].split("\n")[call["callee_line"] - 1]
    assert call["callee"] == callee
    assert line[call["callee_column"] - 1 :].startswith(callee)


def lines_of(repo: Path) -> Callable[[str, int], str]:
    """The ``read_line`` of ``verify``'s checks, for the files of ``repo``."""
    lines = cache(lambda rel: split_source_lines((repo / rel).read_text(encoding="utf-8-sig")))
    return lambda rel, line: lines(rel)[line - 1]


# A call with `@` before what its row names as the callee: the name the call is made by, else the first one in it.
_CALLEES = {
    '@axios[m]("/users")': "axios",
    '@axios?.[m]?.("/users")': "axios",
    '@axios["g" + "et"]("/users")': "axios",
    '(@axios as any)[m]("/users")': "axios",
    '@axios\n  [m]("/users")': "axios",
    '@axios.create()[m]("/users")': "axios",
    '@axios.create<string>()[m]("/users")': "axios",
    '@axios[m]<string>("/users")': "axios",
    '@require("axios")[m]("/users")': "require",
    '@require("axios").default[m]("/users")': "require",
    'axios[@`get`]("/users")': "`get`",
    'axios.create().@get("/users")': "get",
    '@axios({ url: "/users" })': "axios",
    '(typeof @window !== "undefined" ? window.fetch : undefined)!("/users")': "window",
    '(@flag ? fetch : window.fetch)("/users")': "flag",
    '(@flag ? fetch : undefined)?.("/users")': "flag",
    '(@this.flag ? fetch : window.fetch)("/users")': "this",
    '(@window.fetch ?? undefined)("/users")': "window",
    '(@window && window.fetch)("/users")': "window",
    '(@window.fetch || fetch)("/users")': "window",
    '(<typeof fetch>@window.fetch ?? undefined)("/users")': "window",
    '((@window as any).fetch ?? undefined)("/users")': "window",
    '([] as any, @fetch)("/users")': "fetch",
    '(@x = fetch)("/users")': "x",
    '@fetch.bind(window)("/users")': "fetch",
    '@fetch\n.bind(window)("/users")': "fetch",
    'fetch.bind(window).@call(null, "/users")': "call",
    'fetch.@call(window, "/users")': "call",
    'fetch.@apply(window, ["/users"])': "apply",
    '(0, @fetch)("/users")': "fetch",
    '(\n  0,\n  @fetch\n)("/users")': "fetch",
    '(@fetch)("/users")': "fetch",
    '@fetch!("/users")': "fetch",
    '@fetch?.("/users")': "fetch",
    '(@fetch as Fetcher)("/users")': "fetch",
    '(<Fetcher>@fetch)("/users")': "fetch",
    '(@fetch satisfies Fetcher)("/users")': "fetch",
    'window?.@fetch?.("/users")': "fetch",
    '(self.@fetch)("/users")': "fetch",
    'globalThis[@`fetch`]("/users")': "`fetch`",
    'new Api().@request("/users")': "request",
}


def test_every_client_row_carries_a_callee_that_verify_accepts(scan_tree: Callable[..., Scan]) -> None:
    head = (
        'import axios from "axios";\nimport { Api } from "../lib/api";\nconst m = "get";\nlet x;\n'
        "export async function go(flag: boolean) {\n  return "
    )
    files = {"lib/api.ts": "export class Api {\n  request(url: string) {\n    return fetch(url);\n  }\n}\n"}
    files |= {f"forms/f{i}.ts": f"{head}{form.replace('@', '')};\n}}\n" for i, form in enumerate(_CALLEES)}
    method = ClientSpec(kind="method", module="frontend/lib/api.ts", export="Api", member="request", url_arg=0)
    axios = ClientSpec(kind="instance", package="axios", export="default", base_path="")
    scan = scan_tree(files, replace(JS_FRONTEND, clients=(FETCH_SPEC, axios, method)))
    found = {}
    for i, form in enumerate(_CALLEES):
        rows = [c for c in scan.calls if c["file"] == f"frontend/forms/f{i}.ts"]
        found[form] = [(c["callee"], c["callee_line"], c["callee_column"]) for c in rows]
    expected = {}
    for form, callee in _CALLEES.items():
        before = (head + form).split("@")[0].split("\n")
        expected[form] = [(callee, len(before), len(before[-1]) + 1)]
    assert found == expected
    assert not verify.call_site_problems(scan.calls, lines_of(scan.repo))


def test_aliased_client_rows_carry_the_callee_for_route_map_rows(resolution: Scan) -> None:
    result = route_map.build_routes(model(live("GET", "/ping", 0)), resolution.result)
    [row] = [r for r in result["frontend_calls"] if r["file"] == "frontend/app/aliased.ts"]
    assert (row["client"], row["callee"], row["callee_line"], row["callee_column"]) == ("apiFetch", "rawFetch", 2, 27)


def test_a_member_call_split_over_lines_names_the_callee_line(resolution: Scan) -> None:
    call = resolution.one("app/multiline.ts", 3)
    assert (call["column"], call["callee"], call["callee_line"], call["callee_column"]) == (10, "apiFetch", 4, 6)
    result = route_map.build_routes(model(live("GET", "/ml", 0)), resolution.result)
    [row] = [r for r in result["frontend_calls"] if r["file"] == "frontend/app/multiline.ts"]
    assert (row["line"], row["callee_line"], row["callee_column"]) == (3, 4, 6)


def test_re_exports_are_not_uncalled_client_references(resolution: Scan) -> None:
    flagged = {p.file for p in resolution.kinds("unparsed_frontend_callsite")}
    assert "frontend/lib/barrel2.ts" not in flagged
    assert "frontend/app/destructure_rename.ts" not in flagged


def test_a_client_name_whose_declaration_cannot_be_found_is_a_diagnostic(resolution: Scan) -> None:
    assert resolution.at("app/unresolved.ts", 2) == []
    [problem] = [p for p in resolution.kinds("unparsed_frontend_callsite") if p.file == "frontend/app/unresolved.ts"]
    assert (problem.line, problem.step) == (2, "resolve client")
    # The message says what could not be resolved; nothing failed.
    assert problem.message == (
        "frontend/app/unresolved.ts:2: could not resolve callee apiJson: the type checker cannot tell what "
        "value it holds, "
        'so whether it is an API client is unknown (client_not_resolved): api.apiJson("/u/items")'
    )
    # A client-named prop of an untyped parameter may be the client.
    [param] = [p for p in resolution.kinds("unparsed_frontend_callsite") if p.file == "frontend/app/param_binding.ts"]
    assert (param.line, "client_not_resolved" in param.message) == (2, True)
    # A same-named function imported from a package is never a frontend client.
    assert resolution.at("app/external.ts", 2) == []
    assert not [p for p in resolution.problems if p.file == "frontend/app/external.ts"]


def test_a_computed_init_key_is_evaluated_or_makes_the_method_unknown(resolution: Scan) -> None:
    deleted = _call(resolution, "app/keys.ts", "[K]")
    assert (deleted["method"], deleted["method_source"]) == ("DELETE", "init")
    unknown = _call(resolution, "app/keys.ts", "[key]")
    assert (unknown["method"], unknown["method_source"]) == ("UNKNOWN", "unresolved")
    [lim] = [p for p in resolution.kinds("unresolved_http_method") if p.file == "frontend/app/keys.ts"]
    assert "a computed key in the init object may set the method" in lim.message


def test_a_url_that_starts_with_an_unreadable_value_is_not_static(resolution: Scan) -> None:
    assert resolution.paths("app/nullish.ts", 2) == ["/i/default"]
    [problem] = [p for p in resolution.kinds("unresolved_frontend_path") if p.file == "frontend/app/nullish.ts"]
    assert "(url_not_static)" in problem.message


def test_prop_flow_uses_the_default_for_sites_that_omit_the_prop(resolution: Scan) -> None:
    call = _call(resolution, "components/Btn.tsx", "downloadExport({")
    assert sorted((render(u), u["confidence"], u["origin"]) for u in call["urls"]) == [
        ("/a/export", "possible", "prop_flow"),
        ("/b/export", "possible", "prop_flow"),
    ]


def test_prop_flow_follows_const_aliases_and_memo_and_flags_untraceable_sites(resolution: Scan) -> None:
    call = _call(resolution, "components/Btn2.tsx", "downloadExport({")
    assert sorted(render(u) for u in call["urls"]) == ["/a/export", "/b/export", "/c/export"]
    # `observe(...)` is not a known wrapper: its site's value stays unknown and is
    # named, and the URL that is only that value is a diagnostic.
    [lim] = [p for p in resolution.kinds("unresolved_prop_value") if p.file == "frontend/app/page2.tsx"]
    assert "Observed" in lim.message
    assert "ExportBtn2" in lim.message
    [lost] = [p for p in resolution.kinds("unresolved_frontend_path") if p.file == "frontend/components/Btn2.tsx"]
    assert "(url_not_static)" in lost.message


def test_prop_flow_reaches_default_imports_dynamic_and_lazy_sites(resolution: Scan) -> None:
    calls = resolution.at("components/DefaultBtn.tsx", 3)
    assert sorted(render(u) for c in calls for u in c["urls"]) == ["/d/export", "/l/export", "/r/export"]
    named = resolution.at("components/DefaultBtn.tsx", 6)
    assert [render(u) for c in named for u in c["urls"]] == ["/n/export"]
    # `.then((mod) => ({ default: mod.NamedBtn }))` picks its export in a way the
    # analysis cannot read: the site is named, never dropped.
    lims = [p for p in resolution.kinds("unresolved_prop_value") if p.file == "frontend/app/default_sites.tsx"]
    assert ["DynOpaque" in p.message for p in lims] == [True, True]


_DL = (
    'import { downloadExport } from "@/lib/utils/download-export";\nimport React, { memo, forwardRef } from "react";\n'
)
_CLICK = "  return <button onClick={() => downloadExport({ url: path })}>x</button>;\n"
WRAPPED_DEFAULTS = {
    "components/MemoBtn.tsx": _DL
    + "export function ExportBtn({ path }: { path: string }) {\n"
    + _CLICK
    + "}\nexport default memo(ExportBtn);\n",
    "components/ReactMemoBtn.tsx": _DL
    + "function RBtn({ path }: { path: string }) {\n"
    + _CLICK
    + "}\nexport default React.memo(RBtn);\n",
    "components/FwdBtn.tsx": _DL
    + "export default forwardRef(function FwdBtn({ path }: { path: string }, ref) {\n"
    + _CLICK
    + "});\n",
    "components/NestedBtn.tsx": _DL
    + "export default memo(forwardRef(function NestBtn({ path }: { path: string }, ref) {\n"
    + _CLICK
    + "}));\n",
    "components/AnonBtn.tsx": _DL + "export default memo(({ path }: { path: string }) => {\n" + _CLICK + "});\n",
    "app/sites.tsx": (
        'import { lazy } from "react";\n'
        'import Memo, { ExportBtn } from "@/components/MemoBtn";\n'
        'import RMemo from "@/components/ReactMemoBtn";\n'
        'import Fwd from "@/components/FwdBtn";\n'
        'import Nested from "@/components/NestedBtn";\n'
        'import Anon from "@/components/AnonBtn";\n'
        'const Lazy = lazy(() => import("@/components/MemoBtn"));\n'
        "export function Sites() {\n"
        '  return <div><ExportBtn path="/g1/a" /><Memo path="/g1/b" /><Lazy path="/f12" /><RMemo path="/rm" />'
        '<Fwd path="/g2/a" /><Fwd path="/g2/b" /><Nested path="/nest" /><Anon path="/anon" /></div>;\n}\n'
    ),
}


@pytest.mark.parametrize(
    ("rel", "line", "paths"),
    [
        ("components/MemoBtn.tsx", 4, ["/f12", "/g1/a", "/g1/b"]),
        ("components/ReactMemoBtn.tsx", 4, ["/rm"]),
        ("components/FwdBtn.tsx", 4, ["/g2/a", "/g2/b"]),
        ("components/NestedBtn.tsx", 4, ["/nest"]),
        ("components/AnonBtn.tsx", 4, ["/anon"]),
    ],
)
def test_prop_flow_reaches_sites_of_a_wrapped_default_export(
    scan_tree: Callable[..., Scan], rel: str, line: int, paths: list[str]
) -> None:
    """`export default memo(X)`, `React.memo(X)`, `forwardRef(function X ...)`,
    nested wrappers and an anonymous inline component all reach their default
    imports and `lazy()` loads; nothing is dropped or left unexplained.
    """
    scan = scan_tree(base_tree(**WRAPPED_DEFAULTS))
    assert sorted(scan.paths(rel, line)) == paths
    assert scan.problems == []


def test_an_unrelated_component_with_the_same_name_is_not_a_prop_flow_site(resolution: Scan) -> None:
    assert not [p for p in resolution.problems if p.file == "frontend/other/styled.tsx"]
    call = _call(resolution, "components/Btn.tsx", "downloadExport({")
    assert all("zzz" not in render(u) for u in call["urls"])


def test_generated_output_directly_under_frontend_is_skipped(scan_tree: Callable[..., Scan]) -> None:
    call = 'import { apiJson } from "@/lib/api";\nexport const f = () => apiJson("/built");\n'
    scan = scan_tree(
        base_tree(
            EXPORTED_CLIENTS,
            **{"app/build/page.ts": call, "coverage/lcov-report/x.ts": call, "test-results/x.ts": call},
        )
    )
    assert [c["file"] for c in scan.calls] == ["frontend/app/build/page.ts"]


def test_text_with_whitespace_around_the_marker_is_not_a_websocket_url(resolution: Scan) -> None:
    ws = [c for c in resolution.calls if c["kind"] == "websocket" and c["file"] == "frontend/lib/ws.ts"]
    assert [(c["line"], render(c["urls"][0])) for c in ws] == [(2, "/ws/articles/{param:id}/heartbeat")]
    assert all((c["callee"], c["callee_line"], c["callee_column"]) == (None, None, None) for c in ws)


def test_a_concatenated_websocket_url_starts_at_the_expression(resolution: Scan) -> None:
    [ws] = [c for c in resolution.calls if c["file"] == "frontend/lib/ws_concat.ts"]
    assert (ws["kind"], ws["line"], ws["column"]) == ("websocket", 3, 24)
    assert (ws["callee"], ws["callee_line"], ws["callee_column"]) == (None, None, None)
    assert [render(u) for u in ws["urls"]] == ["/ws/articles/{param:id}/heartbeat"]


def test_route_map_end_to_end_on_the_resolution_cases(resolution: Scan) -> None:
    routes = [
        live("GET", "/a/items", 0),
        live("GET", "/c/items", 1),
        live("DELETE", "/d/{id}", 2),
        live("GET", "/d/{id}", 3),
        live("GET", "/a/export", 4),
        live("GET", "/b/export", 5),
    ]
    result = route_map.build_routes(model(*routes), resolution.result)
    pairs = {
        (m["frontend"]["file"], m["backend"]["method"], m["backend"]["path"], m["reason"]) for m in result["matches"]
    }
    assert ("frontend/app/default_reexport.ts", "GET", "/a/items", "literal") in pairs
    assert ("frontend/app/keys.ts", "DELETE", "/d/{id}", "param") in pairs
    assert ("frontend/app/keys.ts", "GET", "/d/{id}", "param") not in pairs
    assert ("frontend/components/Btn.tsx", "GET", "/a/export", "prop_flow") in pairs
    assert ("frontend/components/Btn.tsx", "GET", "/b/export", "prop_flow") in pairs


DEEP_FILES = {
    "app/plus.tsx": "export const big = " + " + ".join(['"a"'] * 20_000) + ";\n",
    "app/arrays.tsx": "export const deep = " + "[" * 3_000 + "1" + "]" * 3_000 + ";\n",
    "app/jsx.tsx": "export const J = () => " + "<div>" * 2_000 + "x" + "</div>" * 2_000 + ";\n",
    "app/ok.ts": 'import { apiJson } from "@/lib/api";\nexport const q = () => apiJson("/ok");\n',
}


def test_deeply_nested_files_are_parsed_and_analyzed_like_any_other(scan_tree: Callable[..., Scan]) -> None:
    """These shapes overflowed the TypeScript 6 parser (a RangeError, reported
    as parse_failed); the native parser handles them, and so does the analysis
    (a 20,000-term `+` chain, 3,000 nested arrays, 2,000 nested JSX elements).
    """
    scan = scan_tree(base_tree(EXPORTED_CLIENTS, **DEEP_FILES))
    assert scan.paths("app/ok.ts", 2) == ["/ok"]
    assert not scan.kinds("parse_failed")
    assert not [
        p
        for p in scan.problems
        if p.file is None or (p.file.startswith("frontend/app/") and p.file != "frontend/app/ok.ts")
    ]


def test_bytes_that_are_not_utf8_are_a_decode_failed_diagnostic(scan_tree: Callable[..., Scan]) -> None:
    scan = scan_tree(
        base_tree(
            EXPORTED_CLIENTS,
            **{
                "app/latin1.ts": (
                    b'import { apiJson } from "@/lib/api";\n// caf\xe9\nexport const q = () => apiJson("/x");\n'
                )
            },
        )
    )
    [problem] = scan.kinds("decode_failed")
    assert (problem.file, problem.step) == ("frontend/app/latin1.ts", "decode file")
    assert "byte 43 is not valid UTF-8" in problem.message
    assert scan.paths("app/latin1.ts", 3) == ["/x"]


def test_a_call_after_bytes_that_are_not_utf8_is_where_python_reads_it(scan_tree: Callable[..., Scan]) -> None:
    # A cut-off sequence and a surrogate are the two the compiler counts its own way.
    line = b'const s = "\xc3\x28 \xe2\x82 \xff \xed\xa0\x80"; apiJson("/x");'
    scan = scan_tree(base_tree(EXPORTED_CLIENTS, **{"app/bad.ts": b'import { apiJson } from "@/lib/api";\n' + line}))
    [call] = scan.at("app/bad.ts", 2)
    read = line.decode(errors="replace")
    assert (call["column"], call["callee"]) == (read.index("apiJson") + 1, "apiJson")


@pytest.mark.parametrize(
    ("encoding", "before"),
    [("utf-8", ""), ("utf-16", ""), ("utf-16", "/* \ud800 */ ")],
    ids=["utf-8", "utf-16", "utf-16-lone-surrogate"],
)
def test_a_call_after_two_byte_order_marks_has_its_own_column_and_callee(
    scan_tree: Callable[..., Scan], encoding: str, before: str
) -> None:
    line = before + 'import { apiJson } from "@/lib/api"; apiJson("/x");\n'
    mark = b"\xef\xbb\xbf" if encoding == "utf-8" else b""
    # The UTF-16 codec writes one mark itself.
    source = mark + ("\ufeff" + line).encode(encoding, "surrogatepass")
    scan = scan_tree(base_tree(EXPORTED_CLIENTS, **{"app/marks.ts": source}))
    [call] = scan.at("app/marks.ts", 1)
    read = source.decode("utf-8-sig" if encoding == "utf-8" else encoding, "replace")
    assert (call["column"], call["callee"]) == (read.index('apiJson("') + 1, "apiJson")


@pytest.mark.parametrize(
    "files",
    [
        {"tsconfig.json": ("\ufeff// \ud800\n" + TSCONFIG).encode("utf-16-le", "surrogatepass")},
        {"app/odd.ts": 'import a from "\\ud800";\nexport * from "\\ud800";\n'},
        {"app/odd.ts": 'export const b = require("\\ud800");\nexport const c = () => import("\\ud800");\n'},
        {
            "app/odd.ts": 'import { apiJson } from "@/lib/api";\nclass A { "\\ud83d"() { return "a" } }\n'
            'export const f = (c: boolean) => apiJson(`/x/${(c ? new A() : new A())["\\ud83d"]()}`);\n'
        },
    ],
    ids=["a-config", "an-imported-name", "a-required-name", "a-member-name"],
)
def test_a_lone_surrogate_outside_the_calls_does_not_lose_the_scan(
    scan_tree: Callable[..., Scan], files: dict[str, str | bytes]
) -> None:
    caller = 'import { apiJson } from "@/lib/api";\napiJson("/x");\n'
    scan = scan_tree(base_tree(EXPORTED_CLIENTS, **{"app/calls.ts": caller, **files}))

    [call] = scan.at("app/calls.ts", 2)
    assert call["callee"] == "apiJson"


_ENDPOINT = Located("case", ast.Pass())
# The include model of the FastAPI version the backend locks.
_COPY = include_model.for_version("0.135.2", source=None)


def live(method: str, path: str, order: int, *, kind: RouteKind = "http", handler: str | None = None) -> LiveRoute:
    return LiveRoute(
        method=method,
        path=path,
        kind=kind,
        handler=handler or f"h{order}",
        handler_id=f"case.routes:h{order}",
        file="backend/case/routes.py",
        line=10 + order,
        registered_file="backend/case/routes.py",
        registered_line=9 + order,
        chain=("case.main:app",),
        mount="static",
        layers=(),
        order=order,
        endpoint=_ENDPOINT,
    )


def model(
    *routes: LiveRoute,
    diagnostics: tuple[Problem, ...] = (),
    limitations: tuple[Problem, ...] = (),
    unmounted: tuple[LiveRoute, ...] = (),
) -> BackendModel:
    sources = FakeSources({})
    resolver = FakeResolver(sources)
    return BackendModel(
        app_id="case.main:app",
        redirect_slashes=False,
        routes=tuple(routes),
        unmounted_routes=unmounted,
        routers=(),
        edges=(),
        diagnostics=diagnostics,
        limitations=limitations,
        files_scanned=1,
        sources=None,
        resolver=resolver,
        dependencies=DependencyResolver(resolver, sources),
    )


class CallFields(TypedDict, total=False, closed=True):
    is_test: bool
    kind: str
    client: str
    function: str
    def_line: int
    method: str
    urls: list[dict[str, object]]
    raw: str


def call(
    path_parts: list[dict[str, str]],
    *,
    file: str = "frontend/lib/api.ts",
    line: int = 1,
    column: int = 10,
    **kw: Unpack[CallFields],
) -> dict[str, object]:
    return {
        "file": file,
        "line": line,
        "column": column,
        "is_test": kw.pop("is_test", False),
        "kind": kw.pop("kind", "call"),
        "client": kw.pop("client", "apiJson"),
        "builder": None,
        "function": kw.pop("function", "fn"),
        "def_line": kw.pop("def_line", 1),
        "method": kw.pop("method", "GET"),
        "method_source": "default",
        "urls": kw.pop("urls", [{"parts": path_parts, "confidence": "exact", "origin": "literal", "via": []}]),
        "raw": kw.pop("raw", "`...`"),
    }


def scan_of(*calls: dict[str, object], problems: list[Problem] | None = None) -> route_map.FrontendScan:
    return route_map.FrontendScan(calls=list(calls), problems=problems or [], files_scanned=1, typescript_version="6")


@pytest.mark.parametrize(
    ("versions", "reached"), [(("1.10.0",), "/files/{name}-{ver}"), (("1.11.2",), "/files/{rest}")]
)
def test_the_locked_starlette_decides_what_a_call_reaches(versions: tuple[str, ...], reached: str) -> None:
    routes = (live("GET", "/files/{name}-{ver}", 0), live("GET", "/files/{rest}", 1))
    result = route_map.build_routes(
        replace(model(*routes), starlette=versions), scan_of(call([{"text": "/files/a--"}]))
    )

    assert [row["backend"]["path"] for row in result["matches"]] == [reached]


def test_build_routes_names_the_app_and_its_include_model() -> None:
    m = replace(model(live("GET", "/a", 0)), include_model=_COPY)
    assert route_map.build_routes(m, scan_of())["app"] == {
        "id": "case.main:app",
        "redirect_slashes": False,
        "fastapi_version": "0.135.2",
        "include_model": "copy",
        "include_model_reason": None,
    }


def test_build_routes_summary_separates_routes_calls_and_rows() -> None:
    m = model(live("GET", "/a", 0), live("GET", "/b", 1))
    scan = scan_of(
        call([{"text": "/a"}], line=1, function="one"),
        call([{"text": "/a"}], line=2, function="two"),
    )
    result = route_map.build_routes(m, scan)
    s = result["summary"]
    assert (s["match_rows"], s["matched_routes"], s["matched_calls"], s["backend_only"]) == (2, 1, 2, 1)
    assert (s["frontend_calls"], s["frontend_only"], s["coverage_pct"]) == (2, 0, 50.0)
    assert result["complete"] is True
    assert result["schema_version"] == 3
    assert [r["path"] for r in result["backend_only"]] == ["/b"]
    assert result["matches"][0]["backend"] == {
        "method": "GET",
        "path": "/a",
        "handler": "h0",
        "file": "backend/case/routes.py",
        "line": 10,
        "library": None,
    }


def library_route(method: str, path: str, order: int, handler: str = "me") -> LiveRoute:
    """A route installed code defines, mounted by the include at backend/app/main.py:170."""
    return replace(
        live(method, path, order, handler=handler),
        file="backend/app/main.py",
        line=170,
        registered_file="backend/app/main.py",
        registered_line=170,
        endpoint=CapturedEndpoint(
            f"fastapi_users.router.users:get_users_router.<locals>.{handler}",
            Library("fastapi-users", "15.0.5", "fastapi_users/router/users.py", 46),
            (),
        ),
    )


def test_a_library_route_matches_calls_but_is_in_neither_backend_only_nor_coverage() -> None:
    m = model(live("GET", "/a", 0), library_route("GET", "/users/me", 1), library_route("POST", "/users/x", 2, "x"))
    scan = scan_of(
        call([{"text": "/a"}], line=1, function="one"),
        call([{"text": "/users/me"}], line=2, function="me"),
        call([{"text": "/users/me"}], line=3, function="again"),
    )
    result = route_map.build_routes(m, scan)
    s = result["summary"]
    assert (s["backend_routes"], s["matched_routes"], s["backend_only"], s["coverage_pct"]) == (1, 1, 0, 100.0)
    assert (s["library_routes"], s["matched_library_routes"]) == (2, 1)
    assert (s["frontend_calls"], s["matched_calls"], s["frontend_only"], s["match_rows"]) == (3, 3, 0, 3)
    assert [r["path"] for r in result["backend_routes"]] == ["/a"]
    assert [(r["path"], (r["library"] or {}).get("dist")) for r in result["library_routes"]] == [
        ("/users/me", "fastapi-users"),
        ("/users/x", "fastapi-users"),
    ]
    assert result["backend_only"] == []
    library_matches = [m for m in result["matches"] if m["backend"]["library"] is not None]
    assert [m["backend"]["path"] for m in library_matches] == ["/users/me", "/users/me"]
    assert library_matches[0]["backend"]["file"] == "backend/app/main.py"
    assert library_matches[0]["backend"]["library"] == {
        "dist": "fastapi-users",
        "version": "15.0.5",
        "file": "fastapi_users/router/users.py",
        "line": 46,
    }
    assert result["matches"][0]["backend"]["library"] is None


def test_a_library_route_without_a_caller_is_not_backend_only_and_a_call_that_hits_none_is_frontend_only() -> None:
    m = model(live("GET", "/a", 0), library_route("GET", "/users/me", 1))
    result = route_map.build_routes(m, scan_of(call([{"text": "/nothing"}], line=1)))
    assert result["backend_only"][0]["path"] == "/a"
    assert [r["path"] for r in result["backend_only"]] == ["/a"]
    assert result["summary"]["matched_library_routes"] == 0
    assert [c["path"] for c in result["frontend_only"]] == ["/nothing"]


def test_the_report_names_where_the_library_defines_a_matched_handler_and_counts_library_routes() -> None:
    m = model(live("GET", "/a", 0), library_route("GET", "/users/me", 1))
    result = route_map.build_routes(m, scan_of(call([{"text": "/users/me"}], line=2, function="me")))
    out = io.StringIO()
    route_map.print_report(result, out=out)
    text = out.getvalue()
    assert "handler me()  [backend/app/main.py:170 · fastapi-users 15.0.5 fastapi_users/router/users.py:46]" in text
    assert "  Backend routes:  1 (0 matched, 1 backend-only)" in text
    assert "  Library routes:  1 (1 matched)" in text
    plain = io.StringIO()
    route_map.print_report(route_map.build_routes(model(live("GET", "/a", 0)), scan_of()), out=plain)
    assert "Library routes" not in plain.getvalue()


def test_the_report_without_a_frontend_still_counts_library_routes() -> None:
    unavailable = route_map.FrontendUnavailable(NO_CLIENTS, None, CLIENTS_FIX, code=ts_bridge.NO_CLIENTS)
    m = model(live("GET", "/a", 0), library_route("GET", "/users/me", 1))
    out = io.StringIO()
    route_map.print_report(route_map.build_routes(m, unavailable), out=out)
    text = out.getvalue()
    assert "  Backend routes:  1\n  Library routes:  1\n  Frontend:        not analyzed: " in text
    assert "Backend only" not in text
    plain = io.StringIO()
    route_map.print_report(route_map.build_routes(model(live("GET", "/a", 0)), unavailable), out=plain)
    assert "Library routes" not in plain.getvalue()


def test_dedupe_keeps_same_line_calls_in_different_files_and_columns() -> None:
    m = model(live("GET", "/squads/{squad_id}", 0))
    parts = [{"text": "/squads/"}, {"hole": "param", "expr": "id"}]
    scan = scan_of(
        call(parts, file="frontend/app/A.tsx", line=39),
        call(parts, file="frontend/app/B.tsx", line=39),
        call(parts, file="frontend/app/B.tsx", line=39, column=40),
        call(
            [],
            file="frontend/lib/api.ts",
            line=5,
            urls=[
                {
                    "parts": [{"text": "/squads?"}, {"hole": "query", "expr": "q"}],
                    "confidence": "exact",
                    "origin": "conditional",
                    "via": [],
                },
                {"parts": [{"text": "/squads"}], "confidence": "exact", "origin": "conditional", "via": []},
            ],
        ),
    )
    result = route_map.build_routes(m, scan)
    rows = [(r["file"], r["line"], r["column"], r["path"]) for r in result["frontend_calls"]]
    assert rows == [
        ("frontend/app/A.tsx", 39, 10, "/squads/{id}"),
        ("frontend/app/B.tsx", 39, 10, "/squads/{id}"),
        ("frontend/app/B.tsx", 39, 40, "/squads/{id}"),
        ("frontend/lib/api.ts", 5, 10, "/squads"),
    ]
    assert result["summary"]["match_rows"] == 3
    assert result["summary"]["frontend_calls"] == 4


def test_build_routes_reports_possible_prop_flow_matches_and_frontend_only_rows() -> None:
    m = model(live("GET", "/admin/audit/investigation/changes/export", 0))
    scan = scan_of(
        call(
            [],
            kind="options",
            client="downloadExport",
            urls=[
                {
                    "parts": [{"text": "/admin/audit/investigation/changes/export"}],
                    "confidence": "possible",
                    "origin": "prop_flow",
                    "via": [],
                },
                {
                    "parts": [{"text": "/admin/audit/investigation/admin-actions/export"}],
                    "confidence": "possible",
                    "origin": "prop_flow",
                    "via": [],
                },
            ],
        ),
    )
    result = route_map.build_routes(m, scan)
    assert [(x["confidence"], x["frontend"]["path"]) for x in result["matches"]] == [
        ("possible", "/admin/audit/investigation/changes/export")
    ]
    assert [r["path"] for r in result["frontend_only"]] == ["/admin/audit/investigation/admin-actions/export"]
    assert result["frontend_calls"][0]["origin"] == "prop_flow"


def test_build_routes_skips_test_calls_and_counts_them() -> None:
    m = model(live("GET", "/a", 0))
    scan = scan_of(call([{"text": "/a"}], is_test=True, file="frontend/test/x.ts"), call([{"text": "/b"}], line=3))
    result = route_map.build_routes(m, scan)
    assert result["summary"]["test_calls_skipped"] == 1
    assert [r["file"] for r in result["frontend_calls"]] == ["frontend/lib/api.ts"]
    assert [r["path"] for r in result["frontend_only"]] == ["/b"]
    assert [r["path"] for r in result["backend_only"]] == ["/a"]


def test_build_routes_limitations_never_flip_complete() -> None:
    lim = limitation("unresolved_http_method", stage="frontend routes", file="frontend/lib/api.ts", line=3, message="m")
    m = model(
        live("GET", "/a", 0), limitations=(limitation("opaque_router_call", stage="s", file="f", line=1, message="x"),)
    )
    result = route_map.build_routes(m, scan_of(call([{"text": "/a"}]), problems=[lim]))
    assert result["complete"] is True
    assert result["summary"]["coverage_pct"] == 100.0
    assert [x["kind"] for x in result["analysis_limitations"]] == ["opaque_router_call", "unresolved_http_method"]


def test_build_routes_any_diagnostic_nulls_coverage() -> None:
    lost = diagnostic("parse_failed", stage="backend", step="parse file", file="backend/x.py", message="m")
    result = route_map.build_routes(model(live("GET", "/ok", 0), diagnostics=(lost,)), scan_of(call([{"text": "/ok"}])))
    assert result["complete"] is False
    assert result["summary"]["coverage_pct"] is None
    assert result["diagnostics"] == [lost.as_dict()]
    assert result["summary"]["backend_routes"] == 1


def test_build_routes_lists_unmounted_routes_separately() -> None:
    dead = live("GET", "/dead", 7)
    result = route_map.build_routes(model(live("GET", "/a", 0), unmounted=(dead,)), scan_of())
    assert [r["path"] for r in result["unmounted_routes"]] == ["/dead"]
    assert [r["path"] for r in result["backend_routes"]] == ["/a"]


INSTANCE_CONFIG = """
[[frontend.clients]]
kind = "instance"
module = "frontend/lib/http.ts"
export = "api"
base_path = "/api"

[[frontend.clients]]
kind = "global"
name = "fetch"
url_arg = 0
init_arg = 1
same_origin_only = true
"""
INSTANCES = parse_config(MINIMAL_CONFIG + INSTANCE_CONFIG).require_frontend()
HTTP_TS = """\
declare const axios: { create(options: { baseURL: string }): any };
export const api = axios.create({ baseURL: "/api" });
api.interceptors.request.use((config: unknown) => config);
export default api;
"""
INSTANCE_CALLS = """\
import api, { api as http } from "../lib/http";
import * as client from "../lib/http";
import { api as viaAlias } from "@/lib/http";

export const list = () => api.get("/accounts");
export const create = (body: unknown) => api.post("/accounts", body);
export const update = (id: string) => api.put(`/accounts/${id}`, {});
export const patch = (id: string) => api.patch(`/accounts/${id}`, {});
export const remove = (id: string) => api.delete(`/accounts/${id}`);
export const headIt = () => api.head("/ping");
export const optionsIt = () => api.options("/ping");
export const typed = () => api.get<string[]>("/typed");
export const renamed = () => http.get("/renamed");
export const aliased = () => viaAlias.get("/aliased");
export const namespaced = () => client.api.get("/namespaced");
export const element = () => api["delete"]("/element");
export const noSlash = () => api.get("relative");
export const root = () => api.get("/");
export const query = (q: string) => api.get(`/search?q=${q}`);
export const requestPost = () => api.request({ url: "/req", method: "post" });
export const requestDefault = () => api.request({ url: "/req-default" });
const URL = "/req-const";
export const requestShorthand = () => api.request({ url: URL, method: "put" });
export const requestDynamic = (method: "get" | "post") => api.request({ url: "/req-dynamic", method });
export const direct = () => api({ url: "/direct", method: "PATCH" });
export const absolute = () => api.get("https://example.com/x");
export const hole = (base: string) => api.get(`${base}/x`);
export const rawOptions = (opts: { url: string }) => api.request(opts);
export const spread = (args: [string]) => api.get(...args);
export const setup = () => api.interceptors.response.use((r: unknown) => r);
export const passed = () => takes(api);
export const picked = () => takes(api.get);
export const copied = api.get;
export const own = (api: { get(url: string): void }) => api.get("/not-the-client");
declare function takes(x: unknown): void;
"""
FETCH_CALLS = """\
import { fetch as shadow } from "../lib/shadow";

const LATEST = "https://api.example.com/releases/latest";
const ABSOLUTE = (name: string) => `https://example.com/${name}`;

export const same = () => fetch("/api/agents/1/chat", { method: "POST" });
export const dynamic = (id: string) => fetch(`/api/agents/${id}/chat`);
export const external = () => fetch(LATEST, { headers: {} });
export const external2 = () => fetch(ABSOLUTE("x"));
export const protocolRelative = () => fetch("//cdn.example.com/x");
export const unknownBase = (base: string) => fetch(`${base}/x`);
export const imported = () => shadow("/shadowed");
export function local(fetch: (url: string) => void) {
  fetch("/local");
}
export const viaGlobalThis = () => globalThis.fetch("/api/x");
"""


@pytest.fixture(scope="module")
def instances(scan_tree: Callable[..., Scan]) -> Scan:
    tree = {
        "tsconfig.json": TSCONFIG,
        "lib/http.ts": HTTP_TS,
        "lib/shadow.ts": "export const fetch = (url: string) => url;\n",
        "app/calls.ts": INSTANCE_CALLS,
        "app/fetches.ts": FETCH_CALLS,
    }
    return scan_tree(tree, INSTANCES)


def _instance_line(snippet: str, source: str = INSTANCE_CALLS) -> int:
    return next(i + 1 for i, line in enumerate(source.split("\n")) if snippet in line)


def _instance(scan: Scan, snippet: str) -> list[tuple[str, str]]:
    return [(c["method"], render(u)) for c in scan.at("app/calls.ts", _instance_line(snippet)) for u in c["urls"]]


@pytest.mark.parametrize(
    ("snippet", "expected"),
    [
        ("const list", ("GET", "/api/accounts")),
        ("const create", ("POST", "/api/accounts")),
        ("const update", ("PUT", "/api/accounts/{param:id}")),
        ("const patch", ("PATCH", "/api/accounts/{param:id}")),
        ("const remove", ("DELETE", "/api/accounts/{param:id}")),
        ("const headIt", ("HEAD", "/api/ping")),
        ("const optionsIt", ("OPTIONS", "/api/ping")),
        ("const typed", ("GET", "/api/typed")),
        ("const element", ("DELETE", "/api/element")),
        ("const noSlash", ("GET", "/api/relative")),
        ("const root", ("GET", "/api/")),
        ("const query", ("GET", "/api/search?q={query:q}")),
    ],
)
def test_instance_verbs_take_the_method_from_the_member_and_the_base_path_from_the_config(
    instances: Scan, snippet: str, expected: tuple[str, str]
) -> None:
    assert _instance(instances, snippet) == [expected]
    [call] = instances.at("app/calls.ts", _instance_line(snippet))
    assert (call["kind"], call["client"]) == ("instance", "api")
    assert call["method_source"] == "member"


def test_an_instance_is_followed_through_default_named_aliased_and_namespace_imports(instances: Scan) -> None:
    assert _instance(instances, "const renamed") == [("GET", "/api/renamed")]
    assert _instance(instances, "const aliased") == [("GET", "/api/aliased")]
    assert _instance(instances, "const namespaced") == [("GET", "/api/namespaced")]
    [row] = instances.at("app/calls.ts", _instance_line("const renamed"))
    assert (row["callee"], row["client"]) == ("get", "api")


def test_instance_request_reads_url_and_method_from_the_config_object(instances: Scan) -> None:
    assert _instance(instances, "const requestPost") == [("POST", "/api/req")]
    assert _instance(instances, "const requestDefault") == [("GET", "/api/req-default")]
    assert _instance(instances, "const requestShorthand") == [("PUT", "/api/req-const")]
    [call] = instances.at("app/calls.ts", _instance_line("const requestPost"))
    assert call["method_source"] == "init"
    assert _instance(instances, "const direct") == [("PATCH", "/api/direct")]


def test_instance_request_with_an_unreadable_method_is_unknown_and_reported(instances: Scan) -> None:
    [call] = instances.at("app/calls.ts", _instance_line("const requestDynamic"))
    assert (call["method"], call["method_source"]) == ("UNKNOWN", "unresolved")
    [limit] = [p for p in instances.kinds("unresolved_http_method") if p.line == call["line"]]
    assert limit.message.startswith("api call: HTTP method could not be evaluated")


def test_instance_calls_that_cannot_be_read_are_diagnostics_not_rows(instances: Scan) -> None:
    for snippet, kind in [
        ("const hole", "unresolved_frontend_path"),
        ("const rawOptions", "unparsed_frontend_callsite"),
        ("const spread", "unparsed_frontend_callsite"),
    ]:
        line = _instance_line(snippet)
        assert instances.at("app/calls.ts", line) == [], snippet
        assert [p.kind for p in instances.problems if p.file == "frontend/app/calls.ts" and p.line == line] == [kind]


def test_instance_setup_members_are_not_calls_or_references(instances: Scan) -> None:
    line = _instance_line("const setup")
    assert instances.at("app/calls.ts", line) == []
    assert [p for p in instances.problems if p.line == line] == []
    assert [p for p in instances.problems if p.file == "frontend/lib/http.ts"] == []


def test_an_instance_passed_on_or_copied_by_member_is_reported_as_an_uncalled_reference(instances: Scan) -> None:
    for snippet in ("const passed", "const picked", "const copied"):
        line = _instance_line(snippet)
        assert [p.kind for p in instances.problems if p.file == "frontend/app/calls.ts" and p.line == line] == [
            "unparsed_frontend_callsite"
        ], snippet


def test_a_local_with_the_instance_name_is_not_the_instance(instances: Scan) -> None:
    line = _instance_line("const own")
    assert instances.at("app/calls.ts", line) == []
    assert [p for p in instances.problems if p.file == "frontend/app/calls.ts" and p.line == line] == []


def _fetch(scan: Scan, snippet: str) -> list[tuple[str, str]]:
    line = _instance_line(snippet, FETCH_CALLS)
    return [(c["method"], render(u)) for c in scan.at("app/fetches.ts", line) for u in c["urls"]]


def test_global_fetch_with_a_same_origin_path_is_a_call_with_the_init_method(instances: Scan) -> None:
    assert _fetch(instances, "const same") == [("POST", "/api/agents/1/chat")]
    assert _fetch(instances, "const dynamic") == [("GET", "/api/agents/{param:id}/chat")]
    [call] = instances.at("app/fetches.ts", _instance_line("const same", FETCH_CALLS))
    assert (call["kind"], call["client"], call["method_source"]) == ("global", "fetch", "init")


def test_global_fetch_of_an_absolute_url_is_no_call_and_no_diagnostic(instances: Scan) -> None:
    for snippet in ("const external ", "const external2", "const protocolRelative"):
        line = _instance_line(snippet, FETCH_CALLS)
        assert instances.at("app/fetches.ts", line) == [], snippet
        assert [p for p in instances.problems if p.file == "frontend/app/fetches.ts" and p.line == line] == []


def test_global_fetch_of_an_unreadable_base_is_a_diagnostic(instances: Scan) -> None:
    line = _instance_line("const unknownBase", FETCH_CALLS)
    assert [p.kind for p in instances.problems if p.file == "frontend/app/fetches.ts" and p.line == line] == [
        "unresolved_frontend_path"
    ]


def test_an_imported_or_local_fetch_is_not_the_global_one(instances: Scan) -> None:
    for snippet in ("const imported", 'fetch("/local")'):
        assert instances.at("app/fetches.ts", _instance_line(snippet, FETCH_CALLS)) == [], snippet
    assert _fetch(instances, "const viaGlobalThis") == [("GET", "/api/x")]


def test_instance_and_global_rows_match_backend_routes_without_a_diagnostic(instances: Scan) -> None:
    result = route_map.build_routes(
        model(
            live("GET", "/api/accounts", 0), live("POST", "/api/agents/{agent_id}/chat", 1), live("GET", "/api/x", 2)
        ),
        instances.result,
    )
    matched = {(m["backend"]["path"], m["frontend"]["function"], m["frontend"]["client"]) for m in result["matches"]}
    assert ("/api/accounts", "list", "api") in matched
    assert ("/api/agents/{agent_id}/chat", "same", "fetch") in matched


PACKAGE_CONFIG = """
[[frontend.clients]]
kind = "instance"
package = "axios"

[[frontend.clients]]
kind = "instance"
package = "got"
export = "got"
base_path = "/api"
"""
PACKAGES = parse_config(MINIMAL_CONFIG + PACKAGE_CONFIG).require_frontend()
PACKAGE_CALLS = """\
import axios from "axios";
import http, { create as made } from "axios";
import { got as client } from "got";
import other from "other";

export const bare = () => axios.get("/api/public/invoices/1");
export const post = (token: string) => axios.post(`/api/public/invoices/${token}`, {});
export const renamed = () => http.delete("/api/renamed");
export const request = () => axios.request({ url: "/api/req", method: "put" });
export const named = () => client.get("/accounts");
export const notConfigured = () => other.get("/api/other");
export const otherExport = () => made.get("/api/made");
export const created = axios.create({ baseURL: "/api" });
export const guard = (e: unknown) => axios.isAxiosError(e);
export const own = (axios: { get(url: string): void }) => axios.get("/api/not-the-package");
"""


@pytest.fixture(scope="module")
def packages(scan_tree: Callable[..., Scan]) -> Scan:
    return scan_tree({"tsconfig.json": TSCONFIG, "app/calls.ts": PACKAGE_CALLS}, PACKAGES)


def _package(scan: Scan, snippet: str) -> list[tuple[str, str]]:
    line = _instance_line(snippet, PACKAGE_CALLS)
    return [(c["method"], render(u)) for c in scan.at("app/calls.ts", line) for u in c["urls"]]


def test_a_package_default_import_is_an_instance_wherever_it_is_imported(packages: Scan) -> None:
    assert _package(packages, "const bare") == [("GET", "/api/public/invoices/1")]
    assert _package(packages, "const post") == [("POST", "/api/public/invoices/{param:token}")]
    assert _package(packages, "const renamed") == [("DELETE", "/api/renamed")]
    assert _package(packages, "const request") == [("PUT", "/api/req")]
    [call] = packages.at("app/calls.ts", _instance_line("const bare", PACKAGE_CALLS))
    assert (call["kind"], call["client"], call["method_source"]) == ("instance", "axios", "member")


def test_a_package_named_export_takes_the_base_path_and_is_labelled_by_its_export(packages: Scan) -> None:
    assert _package(packages, "const named") == [("GET", "/api/accounts")]
    [call] = packages.at("app/calls.ts", _instance_line("const named", PACKAGE_CALLS))
    assert call["client"] == "got"


def test_only_the_configured_package_and_export_are_clients(packages: Scan) -> None:
    for snippet in ("const notConfigured", "const otherExport", "const own"):
        assert packages.at("app/calls.ts", _instance_line(snippet, PACKAGE_CALLS)) == [], snippet
    assert packages.problems == []


def test_a_bare_package_call_matches_its_backend_route(packages: Scan) -> None:
    result = route_map.build_routes(model(live("GET", "/api/public/invoices/{token}", 0)), packages.result)
    assert [(m["backend"]["path"], m["frontend"]["client"]) for m in result["matches"]] == [
        ("/api/public/invoices/{token}", "axios")
    ]


THROUGH_HEAD = 'import axios from "axios";\nimport { api } from "../lib/http";\nimport { copy } from "../lib/copy";\n'
NOT_CALLED = "client_reference_not_called"
UNREAD = ("UNKNOWN", "/x")
# A request made through an instance other than as `api.get(url)`: the rows of the one-line file, and how often it says
# that the client is referenced without being called.
THROUGH_INSTANCE: dict[str, tuple[list[tuple[str, str]], int]] = {
    'const m = "post"; api[m]("/x");': ([("POST", "/api/x")], 0),
    'api[pick()]("/x");': ([("UNKNOWN", "/api/x")], 0),
    'axios[pick() ? "put" : "post"]("/x");': ([UNREAD], 0),
    'axios[pick()]({ url: "/x", method: "put" });': ([UNREAD], 0),
    'const one = "request"; axios[one]({ url: "/x", method: "put" });': ([("PUT", "/x")], 0),
    'const one = "defaults"; axios[one]("/x");': ([], 0),
    'const c = axios; c.post("/x");': ([("POST", "/x")], 0),
    'const c = axios, d = c; d("/x");': ([("GET", "/x")], 0),
    'copy.put("/x");': ([("PUT", "/x")], 0),
    'const old = require("axios"); old.get("/x");': ([("GET", "/x")], 0),
    'const { get: read } = require("axios").default ?? {}; read("/x");': ([], 0),
    'const { get } = api; get("/x");': ([], 1),
    'const { get } = axios; get("/x");': ([], 1),
    'const { "post": send } = axios; send("/x");': ([], 1),
    'const { defaults, ...rest } = axios; rest.get("/x");': ([], 1),
    'const save = axios.post; save("/x");': ([], 1),
    'const save = copy.post; save("/x");': ([], 1),
    '["/x"].map(axios.get);': ([], 1),
    'const save = axios.post.bind(axios); save("/x");': ([], 1),
    'const save = api[pick()]; save("/x");': ([], 1),
    "const wrapped: any = {}; wrapped.get = axios[pick()];": ([], 1),
    # An instance being set up, or passed whole.
    'axios.defaults.headers.common[pick()] = "1";': ([], 0),
    "axios.interceptors.request.use((config) => config);": ([], 0),
    "api.interceptors.response.use((response) => response);": ([], 0),
    "const { CancelToken, interceptors } = axios;": ([], 0),
    "const source = axios.CancelToken.source();": ([], 0),
    "axiosRetry(axios, { retries: 1 });": ([], 0),
    "const failed = axios.isAxiosError(error);": ([], 0),
}


@pytest.fixture(scope="module")
def member_uses(scan_tree: Callable[..., Scan]) -> Scan:
    config = (
        MINIMAL_CONFIG + '[[frontend.clients]]\nkind = "instance"\nmodule = "frontend/lib/http.ts"\nexport = "api"\n'
        'base_path = "/api"\n' + '[[frontend.clients]]\nkind = "instance"\npackage = "axios"\n'
    )
    tree = {
        "tsconfig.json": TSCONFIG,
        "package.json": '{ "dependencies": { "axios": "1" } }\n',
        "lib/http.ts": HTTP_TS,
        "lib/copy.ts": 'import axios from "axios";\nexport const copy = axios;\n',
        **{f"app/use{n}.ts": THROUGH_HEAD + line + "\nexport {};\n" for n, line in enumerate(THROUGH_INSTANCE)},
    }
    return scan_tree(tree, parse_config(config).require_frontend())


@pytest.mark.parametrize("line", THROUGH_INSTANCE)
def test_a_request_through_an_instance_is_a_row_or_is_said(member_uses: Scan, line: str) -> None:
    rows, not_called = THROUGH_INSTANCE[line]
    file = f"app/use{list(THROUGH_INSTANCE).index(line)}.ts"
    found = [(c["method"], render(u)) for c in member_uses.calls if c["file"] == f"frontend/{file}" for u in c["urls"]]
    said = [p.message for p in member_uses.problems if p.file == f"frontend/{file}"]
    assert found == rows, said
    assert sum(NOT_CALLED in message for message in said) == not_called, said
    unread = [message for message in said if "the member it calls is not a string constant" in message]
    assert len(unread) == sum(method == "UNKNOWN" for method, _ in rows), said
    assert len(said) == not_called + len(unread), said


# Each rewrites the instance, which the reply of every other call of the program then says, so they stand apart.
@pytest.mark.parametrize(
    "line",
    ["axios[pick()] = () => 1; delete axios[pick()];", "const key = pick(); axios[key] = wrap(axios[key]);"],
)
def test_patching_an_instance_by_a_key_is_quiet(scan_tree: Callable[..., Scan], line: str) -> None:
    tree = {"tsconfig.json": TSCONFIG, "app/setup.ts": f'import axios from "axios";\n{line}\n'}
    scan = scan_tree(tree, PACKAGES)
    assert scan.calls == []
    assert scan.problems == []


# The built-in `fetch` reached other than as `fetch(…)`, outside any client: the rows of a tree whose two `lib` files
# hand it on. What never requests, or requests another service, gives nothing.
REACHED_FETCH: dict[str, list[tuple[str, str]]] = {
    'window.fetch("/api/x");': [("GET", "/api/x")],
    'window?.fetch("/api/x");': [("GET", "/api/x")],
    'globalThis.fetch("/api/x", { method: "POST" });': [("POST", "/api/x")],
    'self["fetch"]("/api/x");': [("GET", "/api/x")],
    'fetch.call(null, "/api/x", { method: "PUT" });': [("PUT", "/api/x")],
    'window.fetch.call(window, "/api/x");': [("GET", "/api/x")],
    'window.fetch.bind(window)("/api/x");': [("GET", "/api/x")],
    'const send = fetch; send("/api/x");': [("GET", "/api/x")],
    'const send = window.fetch.bind(window); send("/api/x");': [("GET", "/api/x")],
    'const send = fetch, on = send; on("/api/x");': [("GET", "/api/x")],
    'const { fetch: send } = window; send("/api/x");': [("GET", "/api/x")],
    'held("/api/x");': [("GET", "/api/x")],
    'window.fetch("https://example.com/x");': [],
    # A replacement of the global passes its own parameters on; what it requests besides is a call.
    "const raw = window.fetch; window.fetch = (input: string, init?: object) => raw(input, init);": [],
    "const raw = fetch; globalThis.fetch = function (input: string) { return raw.call(this, input); };": [],
    "const raw = fetch; self.fetch = (...args: [string]) => raw(...args);": [],
    'const raw = fetch; window.fetch = (input: string) => { raw("/api/x"); return raw(input); };': [("GET", "/api/x")],
    'useSWR("/api/x", fetch);': [],
    "createClient({ fetch });": [],
    'const env = { ASSETS: { fetch: (url: string) => url } }; env.ASSETS.fetch("/api/x");': [],
    'const fetch = (url: string) => url; fetch("/api/x");': [],
    'import send from "node-fetch"; send("/api/x");': [],
    'globalThis.window.fetch("/api/x");': [("GET", "/api/x")],
    'fetch.apply(null, ["/api/x"]);': [("GET", "/api/x")],
    'window.fetch.apply(window, ["/api/x", { method: "POST" }]);': [("POST", "/api/x")],
    'import * as F from "../lib/send"; F.send("/api/x");': [("GET", "/api/x")],
    'import { send } from "../lib/send"; send("/api/x");': [("GET", "/api/x")],
    'import { send as other } from "../lib/send"; other("/api/x");': [("GET", "/api/x")],
    'import go from "../lib/send"; go("/api/x");': [("GET", "/api/x")],
    'global.fetch("/api/x");': [("GET", "/api/x")],
    '(window.fetch ?? fetch)("/api/x");': [("GET", "/api/x")],
    'const f = window.fetch && window.fetch.bind(window); f("/api/x");': [("GET", "/api/x")],
    'declare const flag: boolean; (flag ? window.fetch : fetch)("/api/x");': [("GET", "/api/x")],
    'const f = typeof window !== "undefined" ? window.fetch : undefined; f?.("/api/x");': [("GET", "/api/x")],
    'const f = typeof window !== "undefined" ? window.fetch : null; f!("/api/x");': [("GET", "/api/x")],
    'declare const on: boolean; const f = on && window.fetch; if (f) f("/api/x");': [("GET", "/api/x")],
    'declare const on: boolean; (on && window.fetch.bind(window) || undefined)?.("/api/x");': [("GET", "/api/x")],
    'declare const on: boolean; const f: any = on ? undefined : null; f?.("/api/x");': [],
    # Code that never requests, or not with `fetch`.
    'function f(ctx: any) { return ctx.fetch("/api/x"); }': [],
    'function f(fetch: (url: string) => void) { fetch("/api/x"); }': [],
    'export function go() { const fetch = (url: string) => url; return fetch("/api/x"); }': [],
    "createClient({ fetch }); new Sdk({ fetch: window.fetch.bind(window) });": [],
    'const server = { fetch(url: string) { return url; } }; server.fetch("/api/x");': [],
    'const app = new Hono(); app.fetch(new Request("/api/x"));': [],
    'class A { fetch = (url: string) => url; go() { return this.fetch("/api/x"); } }': [],
    'function local(send: (url: string) => void) { send("/api/x"); }': [],
    # Holders the docs list as not followed.
    'const get = () => fetch; get()("/api/x");': [],
    '[fetch][0]("/api/x");': [],
    'const o = { get f() { return fetch; } }; o.f("/api/x");': [],
    # No computed key writes a `#private` field.
    'class A { [k: string]: any; #f = pick(); go(k: string) { this[k] = fetch; return this.#f("/api/x"); } }': [],
    'const g = typeof window !== "undefined" ? window : globalThis; g.fetch("/api/x");': [],
    'fetch.apply(null, ["https://example.com/x"]);': [],
    'const f = pick() ? fetch : other; f("https://example.com/x");': [],
}

# What is called may be `fetch` or something else: said, with no row.
UNSURE_FETCH = {
    'declare const flag: boolean, other: any; (flag ? window.fetch : other)("/api/x");': "fetch_uncertain",
    '(globalThis.custom ?? fetch)("/api/x");': "fetch_uncertain",
    'declare const o: any; const f = o.fetch ?? fetch; f("/api/x");': "fetch_uncertain",
    'const f = typeof window !== "undefined" ? window.fetch : require("node-fetch"); f("/api/x");': "fetch_uncertain",
    'let send = fetch; if (pick()) send = other; send("/api/x");': "fetch_uncertain",
    'function get(f = fetch) { return f("/api/x"); }': "fetch_uncertain",
    'const { fetch: f = fetch } = pick(); f("/api/x");': "fetch_uncertain",
    'const deps = { fetch }; deps.fetch = pick(); deps.fetch("/api/x");': "fetch_uncertain",
    'class A { constructor(private f = fetch) {} go() { return this.f("/api/x"); } }': "fetch_uncertain",
    'function go(deps = { fetch }) { return deps.fetch("/api/x"); }': "fetch_uncertain",
    'function go({ deps = { fetch } }) { return deps.fetch("/api/x"); }': "fetch_uncertain",
    'declare const o: object; const { fetch: f } = { fetch: globalThis.fetch, ...o }; f("/api/x");': "fetch_uncertain",
    'declare const o: object; const deps = { fetch, ...o }; deps.fetch("/api/x");': "fetch_uncertain",
    'declare const k: string; const deps = { fetch, [k]: 1 }; deps.fetch("/api/x");': "fetch_uncertain",
    (
        'class A { f = fetch; constructor(o: object) { Object.assign(this, o); } go() { return this.f("/api/x"); } }'
    ): "fetch_uncertain",
    (
        "class A { [k: string]: any; f = fetch; constructor(o: any) { for (const k in o) this[k] = o[k]; } go() { "
        'return this.f("/api/x"); } }'
    ): "fetch_uncertain",
    'class A { f = fetch; go() { return this.f("/api/x"); } } const a = new A(); a.f = pick();': "fetch_uncertain",
    'class A { f = fetch; go() { return this.f("/api/x"); } } class B extends A { f = pick(); }': "fetch_uncertain",
    (
        'class A { f = fetch; go() { return this.f("/api/x"); } } class B extends A {} class C extends B { '
        "constructor() { super(); this.f = pick(); } }"
    ): "fetch_uncertain",
    'let send = fetch; send("/api/x");': "fetch_uncertain",
    'var send = window.fetch; send("/api/x");': "fetch_uncertain",
    'import * as F from "../lib/send"; const { send } = F; send("/api/x");': "fetch_uncertain",
    'export async function go() { const { send } = await import("../lib/send"); send("/api/x"); }': "fetch_uncertain",
    'import { deps } from "../lib/send"; deps.fetch("/api/x");': "fetch_uncertain",
    'const deps = { fetch }; deps.fetch("/api/x");': "fetch_uncertain",
    'const deps = { get: window.fetch }; deps.get("/api/x");': "fetch_uncertain",
    'const deps = { got: window["fetch"] }; deps.got("/api/x");': "fetch_uncertain",
    'interface D { fetch: typeof fetch } const deps: D = { fetch }; deps.fetch("/api/x");': "fetch_uncertain",
    'const deps: { got: typeof fetch } = { got: window.fetch }; deps.got("/api/x");': "fetch_uncertain",
    'declare const options: object; const deps = { ...options, fetch }; deps.fetch("/api/x");': "fetch_uncertain",
    'class A { f = window.fetch.bind(window); go() { return this.f("/api/x"); } }': "fetch_uncertain",
    'class A { static f = fetch; go() { return A.f("/api/x"); } }': "fetch_uncertain",
    'class A { #f = fetch; go() { return this.#f("/api/x"); } }': "fetch_uncertain",
    'class A { #fetch = globalThis.fetch.bind(globalThis); go() { return this.#fetch("/api/x"); } }': "fetch_uncertain",
    'class A { static #f = fetch; static go() { return A.#f("/api/x"); } }': "fetch_uncertain",
    (
        'class A { #f: typeof fetch; constructor() { this.#f = window.fetch; } go() { return this.#f("/api/x"); } }'
    ): "fetch_uncertain",
    (
        'class A { #f: any; constructor(f = fetch) { this.#f = f; } go() { return this.#f("/api/x"); } }'
    ): "fetch_uncertain",
    'class A { #f = fetch; go() { const send = this.#f; return send("/api/x"); } }': "fetch_uncertain",
    (
        "declare const o: object; class A { f = fetch; constructor() { Object.assign(o, o); this.g = 1; } g: "
        'number; go() { return this.f("/api/x"); } } class B extends A { h = 1; }'
    ): "fetch_uncertain",
    (
        "class A { private f: typeof fetch; constructor() { this.f = window.fetch; } go() { return "
        'this.f("/api/x"); } }'
    ): "fetch_uncertain",
    '(window.fetch ?? poly)("/api/x");': "fetch_uncertain",
    '(globalThis.fetch || poly)("/api/x");': "fetch_uncertain",
    (
        'let f: typeof fetch; if (typeof window !== "undefined") f = window.fetch.bind(window); f!("/api/x");'
    ): "fetch_uncertain",
    # What holds `fetch` without being a const of it.
    'let { fetch: f } = window; f("/api/x");': "fetch_uncertain",
    'const { fetch: f = pick() } = window; f("/api/x");': "fetch_uncertain",
    'const box = { deps: { fetch } }; box.deps.fetch("/api/x");': "fetch_uncertain",
    'let deps = { fetch }; function configure(d: any) { deps = d; } deps.fetch("/api/x");': "fetch_uncertain",
    (
        "declare function createContext<T>(v: T): { v: T }; declare function useContext<T>(c: { v: T }): T; const "
        'api = useContext(createContext({ fetch })); api.fetch("/api/x");'
    ): "fetch_uncertain",
    'const deps = { fetch }; deps.fetch = pick(); const { fetch: f } = deps; f("/api/x");': "fetch_uncertain",
    'const go = (d = { fetch }) => { const x = d; return x.fetch("/api/x"); };': "fetch_uncertain",
    'declare function merge<T>(a: T, b: any): T; merge({ fetch }, pick()).fetch("/api/x");': "fetch_uncertain",
    'function make(d = { fetch }) { return d; } make({ fetch: pick() }).fetch("/api/x");': "fetch_uncertain",
    (
        'class A { f = fetch; go() { return this.f("/api/x"); } } const a = new A(); (a as any).f = pick();'
    ): "fetch_uncertain",
    (
        "class Api { private deps = { fetch }; constructor(o: any) { this.deps = o; } load() { return "
        'this.deps.fetch("/api/x"); } }'
    ): "fetch_uncertain",
    (
        'class Api { constructor(private deps = { fetch }) {} load() { return this.deps.fetch("/api/x"); } }'
    ): "fetch_uncertain",
    # A guard with something else to call after it.
    (
        'declare const other: any; const native = typeof window !== "undefined" ? window.fetch : undefined; const '
        'f = native ?? other; f("/api/x");'
    ): "fetch_uncertain",
    (
        'declare const other: any; ((typeof window !== "undefined" ? window.fetch : undefined) ?? other)("/api/x");'
    ): "fetch_uncertain",
    'declare const other: any, on: boolean; (on && fetch || other)("/api/x");': "fetch_uncertain",
    (
        "declare const other: any, on: boolean; const deps = { fetch: on ? fetch : null }; (deps.fetch || "
        'other)("/api/x");'
    ): "fetch_uncertain",
    # Nothing where it is called writes `fetch`.
    (
        'declare const other: any; const native = typeof window !== "undefined" ? window.fetch : undefined; '
        '(native ?? other)("/api/x");'
    ): "fetch_uncertain",
    "declare const a: [string]; fetch.apply(null, a);": "spread_arguments",
}


@pytest.fixture(scope="module")
def reached_fetch(scan_tree: Callable[..., Scan]) -> Scan:
    config = MINIMAL_CONFIG + '[[frontend.clients]]\nkind = "global"\nname = "fetch"\nsame_origin_only = true\n'
    tree = {
        "tsconfig.json": TSCONFIG,
        "lib/held.ts": "export const held = window.fetch.bind(window);\n",
        "lib/send.ts": (
            "export const send = fetch;\nexport const deps = { fetch };\nexport default window.fetch.bind(window);\n"
        ),
        **{
            f"app/use{n}.ts": f'import {{ held }} from "../lib/held";\n{line}\nexport {{}};\n'
            for n, line in enumerate([*REACHED_FETCH, *UNSURE_FETCH])
        },
    }
    return scan_tree(tree, parse_config(config).require_frontend())


@pytest.mark.parametrize("line", REACHED_FETCH)
def test_fetch_reached_another_way_is_a_row_outside_a_client(reached_fetch: Scan, line: str) -> None:
    file = f"frontend/app/use{list(REACHED_FETCH).index(line)}.ts"
    assert [(c["method"], render(u)) for c in reached_fetch.calls if c["file"] == file for u in c["urls"]] == (
        REACHED_FETCH[line]
    )
    assert [p.message for p in reached_fetch.problems if p.file == file] == []


@pytest.mark.parametrize("line", UNSURE_FETCH)
def test_a_call_of_what_may_be_fetch_is_said(reached_fetch: Scan, line: str) -> None:
    file = f"frontend/app/use{len(REACHED_FETCH) + list(UNSURE_FETCH).index(line)}.ts"
    assert [c for c in reached_fetch.calls if c["file"] == file] == []
    [problem] = [p for p in reached_fetch.problems if p.file == file]
    assert f"({UNSURE_FETCH[line]})" in problem.message


def test_a_commonjs_export_of_fetch_is_said(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "lib/added.js": "exports.send = fetch;\n",
        "lib/whole.js": "module.exports = { send: window.fetch.bind(window) };\n",
        "app/use.js": 'const added = require("../lib/added");\nadded.send("/a");\n'
        'const { send } = require("../lib/added");\nsend("/b");\nrequire("../lib/whole").send("/c");\n',
    }
    scan = scan_tree(tree, replace(FRONTEND, tsconfig=None, clients=(FETCH_SPEC,)))
    assert scan.calls == []
    assert [p.message.count("(fetch_uncertain)") for p in scan.problems] == [1, 1, 1]


# How a file that imports a `const` of `fetch` holds it, each a call of `/x` through what holds it.
HELD_AFTER_IMPORT = {
    "in-an-object": "const o = { go: send };\no.go('/x');",
    "in-a-field": "export class A { go = send; run() { return this.go('/x'); } }",
    "as-a-default": "export function f(go = send) { go('/x'); }",
    "assigned": "let go;\ngo = send;\ngo('/x');",
}


@pytest.mark.parametrize("comment", ["", "// fetch\n"], ids=["without-the-word", "with-the-word"])
@pytest.mark.parametrize("use", HELD_AFTER_IMPORT.values(), ids=HELD_AFTER_IMPORT)
def test_a_holder_of_fetch_is_found_whatever_its_file_says(
    scan_tree: Callable[..., Scan], use: str, comment: str
) -> None:
    tree = {
        "d.js": "export const send = globalThis.fetch;\n",
        "app.js": f"{comment}import {{ send }} from './d.js';\n{use}\n",
    }
    scan = scan_tree(tree, JS_FRONTEND)
    assert scan.calls == []
    [problem] = scan.problems
    assert "(fetch_uncertain)" in problem.message


# What makes `send` the built-in `fetch`: the declaration, the call, and whether it is certainly `fetch`.
HOLDERS = {
    "const": ("const send = window.fetch;", "send('/x')", True),
    "copies": ("const first = fetch; const send = first;", "send('/x')", True),
    "bound": ("const send = fetch.bind(null);", "send('/x')", True),
    "taken": ("const { fetch: send } = window;", "send('/x')", True),
    "renamed-taken": ("const deps = { go: window.fetch }; const { go: send } = deps;", "send('/x')", False),
    "chained-assignment": ("let first: any; const send = (first = window.fetch);", "send('/x')", True),
    "assigned": ("let send: any; send = window.fetch;", "send('/x')", False),
    "assigned-inside": ("let send: any; const set = () => { send = window.fetch; };", "send('/x')", False),
    "either": ("const send = pick() ?? window.fetch;", "send('/x')", False),
    "or": ("const send = pick() || fetch;", "send('/x')", False),
    "conditional": ("const send = pick() ? window.fetch : other;", "send('/x')", False),
    "after-a-comma": ("const send = (pick(), window.fetch);", "send('/x')", True),
    "after-and": ("const send = pick() && window.fetch;", "send('/x')", True),
    "a-member": ("const deps = { send: window.fetch };", "deps.send('/x')", False),
    "a-shorthand": ("const send = fetch; const deps = { send };", "deps.send('/x')", False),
    "a-keyed-member": ("const deps = { send: window.fetch }; const first = deps['send'];", "first('/x')", False),
    "a-default-key": ("const deps = { default: window.fetch }; const { default: send } = deps;", "send('/x')", False),
}
# Where the declaration and the call stand.
PLACES = {
    "a-module": "{decl}\n{call};\nexport {{}};",
    "a-global-script": "{decl}\n{call};",
    "a-function": "export function f() {{ {decl} {call}; }}",
    "a-block": "export function f() {{ if (pick()) {{ {decl} {call}; }} }}",
    "an-inner-function": "export function f() {{ {decl} return () => {call}; }}",
    "a-case": "export function f(k: number) {{ switch (k) {{ case 1: {decl} {call}; }} }}",
    "a-namespace": "export namespace N {{ {decl} {call}; }}",
}
# Holders that take more than a declaration and a call: the files of each, its use last, and whether it is certain.
HELD_ELSEWHERE = {
    "a-default-parameter": (["export function f(send = fetch) { send('/x'); }"], False),
    "a-default-taken": (["export function f({ send = fetch }) { send('/x'); }"], False),
    "a-field": (["export class A { send = fetch; go() { return this.send('/x'); } }"], False),
    "a-parameter-property": (
        ["export class A { constructor(private send = fetch) {} go() { this.send('/x'); } }"],
        False,
    ),
    "a-parameter-property-assigned": (
        ["export class A { constructor(public send: any) { send = window.fetch; } go() { this.send('/x'); } }"],
        False,
    ),
    "a-loop": (["export function f() { for (let send = window.fetch; pick(); ) send('/x'); }"], False),
    "a-private-field": (["export class A { #send = fetch; go() { return this.#send('/x'); } }"], False),
    "a-namespace-alias": (
        ["namespace N { export const send = window.fetch; }\nimport go = N.send;\ngo('/x');\nexport {};"],
        True,
    ),
    "a-namespace-across-blocks": (
        ["export namespace N { export const send = window.fetch; }\nexport namespace N { send('/x'); }"],
        True,
    ),
    "another-script": (["var send = window.fetch;", "send('/x');"], False),
    "an-export-list-in-a-namespace": (
        ["export namespace N { const send = window.fetch; export { send }; }\nconst go = N.send;\ngo('/x');"],
        True,
    ),
    "an-export": (
        ["export const send = window.fetch;", "import { send } from './lib0';\nsend('/x');"],
        True,
    ),
    "an-export-taken": (
        ["export const { fetch: send } = window;", "import { send as go } from './lib0';\ngo('/x');"],
        True,
    ),
    "an-export-assigned-later": (
        ["export let send: any;\nsend = window.fetch;", "import { send } from './lib0';\nsend('/x');"],
        False,
    ),
    "an-export-under-another-name": (
        ["const first = window.fetch;\nexport { first as send };", "import { send as go } from './lib0';\ngo('/x');"],
        True,
    ),
    "a-re-export": (
        [
            "export const first = window.fetch;",
            "export { first as send } from './lib0';",
            "import { send } from './lib1';\nsend('/x');",
        ],
        True,
    ),
    "a-copy-exported": (
        [
            "export const first = window.fetch;",
            "import { first } from './lib0';\nexport const send = first;",
            "import { send } from './lib1';\nexport function f() { const go = send; go('/x'); }",
        ],
        True,
    ),
    "a-default-export": (
        ["const first = window.fetch;\nexport default first;", "import send from './lib0';\nsend('/x');"],
        True,
    ),
    "a-default-taken-by-name": (
        [
            "export default window.fetch;",
            "export async function f() { const { default: send } = await import('./lib0'); send('/x'); }",
        ],
        False,
    ),
    "a-default-list": (
        ["const first = window.fetch;\nexport { first as default };", "import send from './lib0';\nsend('/x');"],
        True,
    ),
    "a-star-re-export": (
        ["export const send = window.fetch;", "export * from './lib0';", "import { send } from './lib1';\nsend('/x');"],
        True,
    ),
    "a-namespace-member": (
        ["export const send = window.fetch;", "import * as F from './lib0';\nconst go = F.send;\ngo('/x');"],
        True,
    ),
    "a-namespace-taken-by-assignment": (
        ["export const send = window.fetch;", "import * as F from './lib0';\nlet go: any;\ngo = F.send;\ngo('/x');"],
        False,
    ),
    "a-namespace-taken-by-default": (
        [
            "export const send = window.fetch;",
            "import * as F from './lib0';\nexport function f(go = F.send) { go('/x'); }",
        ],
        False,
    ),
    "an-export-assignment": (
        ["const first = window.fetch;\nexport = first;", "import send = require('./lib0');\nsend('/x');"],
        True,
    ),
}


def _held_trees() -> dict[str, tuple[list[str], bool]]:
    """Each case's files and whether it is certain, with names no other case has: global scripts share theirs."""
    cases = {
        f"{holder}-in-{place}": ([shape.format(decl=decl, call=call)], certain)
        for holder, (decl, call, certain) in HOLDERS.items()
        for place, shape in PLACES.items()
    }
    cases |= HELD_ELSEWHERE
    for n, (case, (files, certain)) in enumerate(cases.items()):
        renamed = [re.sub(r"\b(send|first|deps|go)\b", rf"\g<1>{n}", source) for source in files]
        cases[case] = ([source.replace("./lib", f"./c{n}lib") for source in renamed], certain)
    return cases


HELD_TREES = _held_trees()


@pytest.fixture(scope="module")
def held_fetch(scan_tree: Callable[..., Scan]) -> Scan:
    tree = {"tsconfig.json": TSCONFIG}
    for n, (files, _) in enumerate(HELD_TREES.values()):
        *libs, use = files
        tree |= {f"app/c{n}lib{i}.ts": f"{source}\n" for i, source in enumerate(libs)}
        tree[f"app/c{n}.ts"] = f"{use}\n"
    return scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC,)))


@pytest.mark.parametrize("case", HELD_TREES)
def test_a_holder_of_fetch_is_followed_wherever_it_stands(held_fetch: Scan, case: str) -> None:
    file = f"frontend/app/c{list(HELD_TREES).index(case)}.ts"
    rows = [render(u) for c in held_fetch.calls if c["file"] == file for u in c["urls"]]
    said = [p.message for p in held_fetch.problems if p.file == file]
    if HELD_TREES[case][1]:
        assert (rows, said) == (["/x"], [])
    else:
        assert rows == []
        [message] = said
        assert "(fetch_uncertain)" in message


# `const w = w.window`, here or through two files, ends the reading of what a global object is.
@pytest.mark.parametrize(
    "files",
    [
        {"app/w.ts": 'const w: any = w.window;\nw.fetch("/x");\n'},
        {
            "app/a.ts": 'import { b } from "./b";\nexport const a: any = b.window;\na.fetch("/x");\n',
            "app/b.ts": 'import { a } from "./a";\nexport const b: any = a.window;\nb.fetch("/y");\n',
        },
    ],
    ids=["one-file", "two-files"],
)
def test_a_const_that_is_a_member_of_itself_loses_no_row(scan_tree: Callable[..., Scan], files: dict[str, str]) -> None:
    tree = {"tsconfig.json": TSCONFIG, **files, "app/use.ts": 'fetch("/api/x");\n'}
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC,)))
    assert [render(u) for c in scan.calls for u in c["urls"]] == ["/api/x"]


# Clients that send through an injected fetch: (config, client module, call). The URL is not the client's parameter
# alone, so the request inside is not the client's own by its URL.
_SENDS = "declare const base: string;\n"
INJECTED_FETCH_CLIENTS = {
    "call-direct": (
        ClientSpec(kind="call", module="frontend/lib/api.ts", export="api", url_arg=0),
        "export const api = (path: string, send = fetch) => send(`${base}${path}`);",
        'import { api } from "../lib/api";\napi("/a");',
    ),
    "call-through-call": (
        ClientSpec(kind="call", module="frontend/lib/api.ts", export="api", url_arg=0),
        (
            "declare const o: { fetch?: typeof fetch };\n"
            "export function api(path: string) { const send = o.fetch ?? fetch; return send.call(globalThis, "
            "`${base}${path}`); }"
        ),
        'import { api } from "../lib/api";\napi("/a");',
    ),
    "method-direct": (
        ClientSpec(kind="method", module="frontend/lib/api.ts", export="Api", member="request", url_arg=0),
        (
            "export class Api { constructor(private send = fetch) {} request(path: string) { return "
            "this.send(`${base}${path}`); } }"
        ),
        'import { Api } from "../lib/api";\nnew Api().request("/a");',
    ),
    "method-through-call": (
        ClientSpec(kind="method", module="frontend/lib/api.ts", export="Api", member="request", url_arg=0),
        (
            "export class Api { constructor(private send = fetch) {} request(path: string) { return "
            "this.send.call(globalThis, `${base}${path}`); } }"
        ),
        'import { Api } from "../lib/api";\nnew Api().request("/a");',
    ),
    "made-direct": (
        ClientSpec(kind="call", module="frontend/lib/api.ts", export="api", url_arg=0),
        "function make(send = fetch) { return (path: string) => send(`${base}${path}`); }\nexport const api = make();",
        'import { api } from "../lib/api";\napi("/a");',
    ),
    "made-through-call": (
        ClientSpec(kind="call", module="frontend/lib/api.ts", export="api", url_arg=0),
        (
            "function make(send = fetch) { return (path: string) => send.call(globalThis, `${base}${path}`); }\n"
            "export const api = make();"
        ),
        'import { api } from "../lib/api";\napi("/a");',
    ),
}


@pytest.mark.parametrize("case", INJECTED_FETCH_CLIENTS)
def test_an_injected_fetch_inside_a_read_client_is_quiet(scan_tree: Callable[..., Scan], case: str) -> None:
    client, module, call = INJECTED_FETCH_CLIENTS[case]
    tree = {"tsconfig.json": TSCONFIG, "lib/api.ts": f"{_SENDS}{module}\n", "app/use.ts": f"{call}\nexport {{}};\n"}
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    assert [render(u) for c in scan.calls for u in c["urls"]] == ["/a"]
    assert [p.message for p in scan.problems if p.is_diagnostic] == []


# What a configured `call` client at lib/api.ts sends: its body, the rows besides its caller's and the reasons said.
_OWN = "export const api = async (path: string, send = fetch) => {{ {} }};"
_APPLIES = "export const api = (path: string) => {{ {} }};"
CLIENT_SENDS: dict[str, tuple[str, list[str], list[str]]] = {
    "new-url": (_OWN.format("return send(new URL(path, base));"), [], []),
    "built": (_OWN.format("return send(build(path));"), [], []),
    "appended": (_OWN.format("let url = base; url += path; return send(url);"), [], []),
    "assigned": (_OWN.format("let url; url = base + path; return send(url);"), [], []),
    "another-url": (_OWN.format('await send("/api/refresh"); return send(base + path);'), [], ["fetch_uncertain"]),
    "another-url-applied": (
        _OWN.format('await send.apply(globalThis, ["/api/refresh"]); return send(base + path);'),
        [],
        ["fetch_uncertain"],
    ),
    "apply-own": (_APPLIES.format("const args: [string] = [base + path]; return fetch.apply(window, args);"), [], []),
    "apply-rest": ("export const api = (...args: [string]) => fetch.apply(window, args);", [], []),
    "apply-another": (
        _APPLIES.format('fetch.apply(window, ["/api/refresh"]); return fetch.apply(window, [base + path]);'),
        ["/api/refresh"],
        [],
    ),
}


@pytest.mark.parametrize("case", CLIENT_SENDS)
def test_only_what_a_client_sends_to_its_url_is_its_own(scan_tree: Callable[..., Scan], case: str) -> None:
    module, rows, reasons = CLIENT_SENDS[case]
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="api", url_arg=0)
    tree = {
        "tsconfig.json": TSCONFIG,
        "lib/api.ts": f"{_SENDS}declare function build(path: string): string;\n{module}\n",
        "app/use.ts": 'import { api } from "../lib/api";\napi("/a");\n',
    }
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    assert sorted(render(u) for c in scan.calls for u in c["urls"]) == sorted(["/a", *rows])
    said = [p.message for p in scan.problems if p.is_diagnostic]
    assert len(said) == len(reasons), said
    assert all(f"({r})" in m for r, m in zip(reasons, said, strict=True)), said


# Each helper calls the next one twice with what it was given.
def test_a_long_chain_of_helpers_that_pass_input_on_is_read(
    scan_tree: Callable[..., Scan], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ts_bridge, "ROUTES_TIMEOUT_S", 60)
    helpers = "".join(f"function h{n}(u: any): any {{ return u.ok ? h{n + 1}(u) : h{n + 1}(u); }}\n" for n in range(40))
    patch = f"{_ORIG}{helpers}function h40(u: any) {{ return u; }}\nwindow.fetch = (input: any) => orig(h0(input));\n"
    scan = scan_tree({"tsconfig.json": TSCONFIG, "app/patch.ts": patch}, replace(FRONTEND, clients=(FETCH_SPEC,)))
    assert scan.calls == []
    assert scan.problems == []


# The other branch is another service's URL: nothing is left to say, so neither is the method.
def test_a_replacement_with_nothing_to_say_says_no_method(scan_tree: Callable[..., Scan]) -> None:
    line = 'declare const n: any; window.fetch = (i: string) => orig(i.startsWith("/api") ? `https://x.io${i}` : i, n);'
    tree = {"tsconfig.json": TSCONFIG, "app/patch.ts": f"{_ORIG}{line}\nexport {{}};\n"}
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC,)))
    assert scan.calls == []
    assert scan.problems == []


# A function assigned to the global `fetch`, and what it passes its own arguments to: nothing, since those URLs are
# read where `fetch` is called.
_ORIG = "const orig = window.fetch;\n"
PATCHED_FETCH = {
    "arrow": "window.fetch = async (...args) => { const [resource, config] = args; return orig(resource, config); };",
    "named": "async function patched(input: any, init?: any) { return orig(input, init); }\nwindow.fetch = patched;",
    "const": "const mine = (input: any, init?: any) => orig.apply(window, [input, init]);\nwindow.fetch = mine;",
    "url-of-request": (
        'window.fetch = (input: any, init?: any) => { const url = typeof input === "string" ? input : input.url; '
        "return orig(url, init); };"
    ),
    "instance-of": (
        "window.fetch = (input: any, init?: any) => orig(input instanceof Request ? input.url : String(input), init);"
    ),
    "new-request": (
        "window.fetch = (input: any, init?: any) => { const request = new Request(input, init); return "
        "orig(request); };"
    ),
    "arguments": "window.fetch = function () { return orig.apply(this, arguments); };",
    "arguments-at": "window.fetch = function () { return orig.call(this, arguments[0], arguments[1]); };",
    "spread": "window.fetch = async function (...args) { return await orig.apply(this, args); };",
    "nested": "window.fetch = (input, init) => new Promise((done) => setTimeout(() => done(orig(input, init)), 0));",
    "normalised": (
        "window.fetch = (input: any, init?: any) => { if (input instanceof URL) input = input.toString(); return "
        "orig(input, init); };"
    ),
    "by-name": "window.fetch = (input: any, init?: any) => fetch(input, init);",
    "define-property": (
        'Object.defineProperty(window, "fetch", { configurable: true, value: (input: any, init?: any) => '
        "orig(input, init) });"
    ),
    "define-getter": (
        'const mine = (input: any) => orig(input);\nObject.defineProperty(window, "fetch", { get() { return mine; } });'
    ),
    "define-properties": "Object.defineProperties(window, { fetch: { value: (input: any) => orig(input) } });",
    "object-assign": "Object.assign(window, { fetch: (input: any) => orig(input) });",
    "reflect-set": 'Reflect.set(window, "fetch", (input: any) => orig(input));',
    "factory": "function make() { return (input: any, init?: any) => orig(input, init); }\nwindow.fetch = make();",
    "wrapped": "window.fetch = trace((input: any, init?: any) => orig(input, init));",
    "method": (
        "class Tracker { install() { window.fetch = this.handle.bind(this); } handle(input: any, init?: any) { "
        "return orig(input, init); } }"
    ),
    "as-any": "(window as any).fetch = (input: any, init?: any) => orig(input, init);",
    "node-global": "global.fetch = (input: any, init?: any) => orig(input, init);",
    "plain-name": "fetch = (input: any) => orig(input);",
    "assigned-let": (
        'window.fetch = async (input: any, init?: any) => { let url: string; if (typeof input === "string") url = '
        "input; else url = input.url; return orig(url, init); };"
    ),
    "placeholder-let": (
        'window.fetch = async (input: any, init?: any) => { let url = ""; if (typeof input === "string") { url = '
        "input; } else { url = input.url; } return orig(url, init); };"
    ),
    "local-helper": (
        'function urlOf(input: any) { if (typeof input === "string") return input; if (input instanceof URL) '
        "return input.toString(); return input.url; }\n"
        "window.fetch = (input: any, init?: any) => orig(urlOf(input), init);"
    ),
    "called-helper": (
        "function send(input: any, init?: any) { return orig(input, init); }\n"
        "window.fetch = (input: any, init?: any) => send(input, init);"
    ),
    "called-helper-chain": (
        "const send = (input: any) => orig(input);\n"
        "const retry = (input: any) => send(input).catch(() => send(input));\n"
        "window.fetch = (input: any) => retry(input);"
    ),
    "called-method": (
        "class Tracker { install() { window.fetch = (i: any, n?: any) => this.send(i, n); } private send(i: any, "
        "n: any) { return orig(i, n); } }"
    ),
    "inner-function": (
        "window.fetch = (input: any, init?: any) => { const go = (to: any) => orig(to, init); return go(input); };"
    ),
    "clone": "window.fetch = (input: any, init?: any) => orig(input.clone(), init);",
    "parameter-normalized": (
        'window.fetch = (input: any, init?: any) => { if (typeof input !== "string") input = input.url; return '
        "orig(input, init); };"
    ),
    "url-query": (
        'window.fetch = (input: any) => { const u = new URL(input); u.searchParams.set("t", "1"); return orig(u); };'
    ),
    "mixed": 'window.fetch = (input: string) => orig(input.startsWith("/") ? `/base${input}` : input);',
}


# Replacements that change their input before passing it on: the request they make is reported.
REWRITTEN_INPUT = {
    "parameter": 'window.fetch = (input: any) => { input = "/proxy" + input; return orig(input); };',
    "parameter-in-a-branch": (
        'window.fetch = (input: string) => { if (input.startsWith("/")) input = "/base" + input; return orig(input); };'
    ),
    "compound": 'window.fetch = (input: string) => { input += "/x"; return orig(input); };',
    "helper-parameter": (
        'function send(u: string) { u = "/proxy" + u; return orig(u); }\nwindow.fetch = (input: string) => send(input);'
    ),
    "variable": 'window.fetch = (input: string) => { let url = input; url = "/proxy" + url; return orig(url); };',
    "url-pathname": (
        'window.fetch = (input: any) => { const u = new URL(input); u.pathname = "/proxy" + u.pathname; return '
        "orig(u); };"
    ),
    "url-pathname-let": (
        'window.fetch = (input: any) => { let u: URL; u = new URL(input); u.pathname = "/proxy" + u.pathname; '
        "return orig(u.toString()); };"
    ),
    "url-href": 'window.fetch = (input: any) => { const u = new URL(input); u.href = "/proxy"; return orig(u); };',
}


@pytest.mark.parametrize("line", REWRITTEN_INPUT.values(), ids=REWRITTEN_INPUT)
def test_a_replacement_that_changes_its_input_is_reported(scan_tree: Callable[..., Scan], line: str) -> None:
    tree = {"tsconfig.json": TSCONFIG, "app/patch.ts": f"{_ORIG}{line}\nexport {{}};\n"}
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC,)))
    assert [p.message for p in scan.problems if p.is_diagnostic] != []


# What a replacement hands its input to is quiet only while nothing else uses it: the files, and whether another use
# of the helper is found.
HELPER_USES: dict[str, tuple[list[str], bool]] = {
    "only-called": ([], False),
    "taken-as-a-value": (["export const other = helper;"], True),
    "taken-in-a-function": (["export function f() { return helper; }"], True),
    "another-functions-variable": (["export function f(helper: any) { return helper; }"], False),
    "another-functions-copy": (["export function f(x: any) { const helper = x; return helper; }"], False),
}


@pytest.mark.parametrize(("others", "used"), HELPER_USES.values(), ids=HELPER_USES)
def test_a_helper_of_a_replacement_is_used_where_its_variable_is(
    scan_tree: Callable[..., Scan], others: list[str], used: bool
) -> None:
    patch = f"{_ORIG}function helper(u: any) {{ return orig(u); }}\nwindow.fetch = (input: any) => helper(input);\n"
    tree = {"tsconfig.json": TSCONFIG, "app/patch.ts": patch}
    tree |= {f"app/use{n}.ts": f"{source}\n" for n, source in enumerate(others)}
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC,)))
    assert bool([p for p in scan.problems if p.is_diagnostic]) is used


# Where a module exports the helper, or a function declares it: the files, the first of which replaces `fetch`.
_PATCH = f"{_ORIG}{{helper}}\nwindow.fetch = (input: any) => helper(input);\n"
MODULE_HELPER_USES = {
    "exported-and-imported": (
        [
            _PATCH.format(helper="export function helper(u: any) { return orig(u); }"),
            "import { helper as go } from './use0';\nexport const other = go;",
        ],
        True,
    ),
    "exported-by-default": (
        [
            _PATCH.format(helper="export default function helper(u: any) { return orig(u); }"),
            "import go from './use0';\nexport const other = go;",
        ],
        True,
    ),
    "exported-in-a-list": (
        [
            _PATCH.format(helper="function helper(u: any) { return orig(u); }\nexport { helper };"),
            "import * as P from './use0';\nexport const other = P.helper;",
        ],
        True,
    ),
    "exported-and-not-used": ([_PATCH.format(helper="export function helper(u: any) { return orig(u); }")], False),
    "a-parameter-of-its-name": (
        [_PATCH.format(helper="function helper(helper: any) { return orig(helper); }\nexport const other = helper;")],
        True,
    ),
    "in-a-function": (
        [
            (
                f"{_ORIG}export function install() {{ function helper(u: any) {{ return orig(u); }} window.fetch "
                f"= (input: any) => helper(input); return helper; }}\n"
            )
        ],
        True,
    ),
    "in-a-function-only-called": (
        [
            (
                f"{_ORIG}export function install(helper: any) {{ {{ const helper = (u: any) => orig(u); "
                f"window.fetch = (input: any) => helper(input); }} return helper; }}\n"
            )
        ],
        False,
    ),
}


@pytest.mark.parametrize(("files", "used"), MODULE_HELPER_USES.values(), ids=MODULE_HELPER_USES)
def test_a_module_or_local_helper_of_a_replacement_is_used_where_it_is_reached(
    scan_tree: Callable[..., Scan], files: list[str], used: bool
) -> None:
    tree = {"tsconfig.json": TSCONFIG, **{f"app/use{n}.ts": f"{source}\n" for n, source in enumerate(files)}}
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC,)))
    assert bool([p for p in scan.problems if p.is_diagnostic]) is used


@pytest.fixture(scope="module")
def patched_fetch(scan_tree: Callable[..., Scan]) -> Scan:
    tree = {
        "tsconfig.json": TSCONFIG,
        **{f"app/patch{n}.ts": f"{_ORIG}{line}\nexport {{}};\n" for n, line in enumerate(PATCHED_FETCH.values())},
        "app/side.ts": _ORIG
        + 'window.fetch = (input: any) => { orig("/api/log"); return orig(input); };\nfetch("/api/a");\nexport {};\n',
        "app/prefixed.ts": _ORIG + 'window.fetch = (input: any) => orig("/proxy" + input);\nexport {};\n',
        # A helper that others call, or that gives the input a prefix, makes requests of its own.
        "app/shared.ts": _ORIG
        + "function send(to: any) { return orig(to); }\nwindow.fetch = (input: any) => send(input);\n"
        'send("/api/b");\nexport {};\n',
        "app/rewrites.ts": _ORIG + 'const urlOf = (input: string) => "/proxy" + input;\n'
        "window.fetch = (input: any) => orig(urlOf(input));\nexport {};\n",
    }
    return scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC,)))


@pytest.mark.parametrize("name", PATCHED_FETCH)
def test_what_a_fetch_replacement_passes_on_is_quiet(patched_fetch: Scan, name: str) -> None:
    file = f"frontend/app/patch{list(PATCHED_FETCH).index(name)}.ts"
    rows = [render(u) for c in patched_fetch.calls if c["file"] == file for u in c["urls"]]
    assert rows == (["/base{unknown:input}"] if name == "mixed" else [])
    assert [p.message for p in patched_fetch.problems if p.file == file] == []


def test_what_a_fetch_replacement_requests_itself_is_a_call(patched_fetch: Scan) -> None:
    rows = {
        f: [render(u) for c in patched_fetch.calls if c["file"] == f for u in c["urls"]]
        for f in ("frontend/app/side.ts", "frontend/app/prefixed.ts")
    }
    assert rows == {
        "frontend/app/side.ts": ["/api/log", "/api/a"],
        "frontend/app/prefixed.ts": ["/proxy{unknown:input}"],
    }
    assert [p.message for p in patched_fetch.problems if p.file == "frontend/app/side.ts"] == []
    said = [p.message for p in patched_fetch.problems if p.is_diagnostic and p.file == "frontend/app/shared.ts"]
    assert len(said) == 1
    assert "(url_not_static): orig(to)" in said[0]
    assert [c["urls"] != [] for c in patched_fetch.calls if c["file"] == "frontend/app/rewrites.ts"] == [True]


# Two clients of one maker, and what else uses the maker: the inner request is quiet only where every use of the maker
# is a configured client, since it is the only sign of a call of any other.
_MAKER = "export function make(base) {\n  return (url, init) => fetch(base + url, init);\n}\n"
MADE_TWICE: dict[str, tuple[tuple[str, ...], str, list[str]]] = {
    "both-configured": (("users", "orders"), "", []),
    "one-configured": (("users",), "", ["url_not_static"]),
    "made-elsewhere": (("users", "orders"), 'import { make } from "./made";\nmake("/x")("/c");\n', ["url_not_static"]),
    "handed-on": (
        ("users", "orders"),
        'import { make } from "./made";\nexport const factories = [make];\n',
        ["url_not_static"],
    ),
}


@pytest.mark.parametrize("case", MADE_TWICE)
def test_a_maker_of_more_than_its_configured_clients_keeps_the_inner_diagnostic(
    scan_tree: Callable[..., Scan], case: str
) -> None:
    configured, other, reasons = MADE_TWICE[case]
    clients = (
        FETCH_SPEC,
        *(
            ClientSpec(
                kind="call", module="frontend/lib/made.js", export=name, url_arg=0, init_arg=1, base_path=f"/{name}"
            )
            for name in configured
        ),
    )
    tree = {
        "lib/made.js": _MAKER + 'export const users = make("/users");\nexport const orders = make("/orders");\n',
        "lib/other.js": other or "export {};\n",
        "app/use.js": 'import { users, orders } from "../lib/made";\nusers("/a");\norders("/b");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=clients))
    rows = [render(u) for c in scan.calls if c["file"] == "frontend/app/use.js" for u in c["urls"]]
    assert rows == [f"/{name}/{'a' if name == 'users' else 'b'}" for name in configured]
    said = [p.message for p in scan.problems if p.is_diagnostic and p.file == "frontend/lib/made.js"]
    assert [any(f"({reason})" in message for reason in reasons) for message in said] == [True] * len(reasons), said


# axios as ordinary code spells a request with it: a row, a diagnostic, or nothing where nothing is requested.
AXIOS_USES: dict[str, tuple[list[tuple[str, str]], str]] = {
    'axios.postForm("/api/a", {});': ([("POST", "/api/a")], ""),
    'axios.putForm("/api/a");': ([("PUT", "/api/a")], ""),
    'axios.patchForm("/api/a");': ([("PATCH", "/api/a")], ""),
    'axios.create().get("/api/a");': ([("GET", "/api/a")], ""),
    'axios.create({ timeout: 1 }).post("/api/a");': ([("POST", "/api/a")], ""),
    'axios.create(undefined).get("/api/a");': ([("GET", "/api/a")], ""),
    'axios.create({ baseURL: "" }).get("/api/a");': ([("GET", "/api/a")], ""),
    'const opts = { timeout: 1 }; axios.create(opts).get("/api/a");': ([("GET", "/api/a")], ""),
    'const opts = { baseURL: "/v2" }; axios.create(opts).get("/a");': ([], "instance_base_unknown"),
    'const opts: any = { timeout: 1 }; opts.baseURL = "/v2"; axios.create(opts).get("/a");': (
        [],
        "instance_base_unknown",
    ),
    'const opts: any = { timeout: 1 }; opts.baseURL ||= "/v2"; axios.create(opts).get("/a");': (
        [],
        "instance_base_unknown",
    ),
    (
        'const opts: any = {}; const fill = (o: any) => { o.baseURL ??= "/v2"; }; fill(opts); '
        'axios.create(opts).get("/a");'
    ): (
        [],
        "instance_base_unknown",
    ),
    'axios.create(pick()).get("/a");': ([], "instance_base_unknown"),
    'axios.create({ baseURL: "/v2" }).get("/a");': ([], "instance_base_unknown"),
    'axios.create({ ...pick() }).get("/a");': ([], "instance_base_unknown"),
    'axios.get("https://x.io/b"); request("https://x.io/b"); made("https://x.io/b");': ([], ""),
    'request("/api/a");': ([("GET", "/api/a")], ""),
    'made("/a");': ([("GET", "/v1/a")], ""),
    'const API = "http://localhost:8000"; axios.get(`${API}/api/items`);': ([], "url_not_path"),
    'request("http://127.0.0.1/a");': ([], "url_not_path"),
    'made("http://0.0.0.0:3000/a");': ([], "url_not_path"),
    'axios.get("https://[::1]:8443/a");': ([], "url_not_path"),
    'declare const port: number; axios.get("http://localhost:" + port + "/a");': ([], "url_not_path"),
    'axios.get("https://localhost.example.com/a"); request("https://user@example.com/a");': ([], ""),
    "axios.interceptors.request.use((c) => c);": ([], ""),
    'request("/api/a"); axios[pick()] = () => 1; axios.get("/api/b");': ([("GET", "/api/a"), ("GET", "/api/b")], ""),
}
_AXIOS_HEAD = (
    'import axios from "axios";\nimport { request } from "../lib/api";\nimport { api as made } from "../lib/made";\n'
)


# The member of an instance made where it is used is no reference to a client that goes by its name.
@pytest.mark.parametrize("member", ['axios.create().get("/api/a");', 'axios.create().request({ url: "/api/a" });'])
def test_a_client_named_like_an_instance_member_is_not_referenced_by_it(
    scan_tree: Callable[..., Scan], member: str
) -> None:
    tree = {
        "package.json": '{ "dependencies": { "axios": "1" } }\n',
        "lib/api.js": "export const get = (url) => fetch(url);\nexport const request = (url) => fetch(url);\n",
        "app/use.js": f'import axios from "axios";\n{member}\n',
    }
    clients = (
        FETCH_SPEC,
        ClientSpec(kind="instance", package="axios", export="default"),
        *(ClientSpec(kind="call", module="frontend/lib/api.js", export=name, url_arg=0) for name in ("get", "request")),
    )
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=clients))
    assert [render(u) for c in scan.calls if c["file"] == "frontend/app/use.js" for u in c["urls"]] == ["/api/a"]
    assert [p.message for p in scan.problems if p.is_diagnostic] == []


@pytest.fixture(
    scope="module", params=['{ "dependencies": { "axios": "1" } }\n', "{}\n"], ids=["declared", "undeclared"]
)
def axios_uses(request: pytest.FixtureRequest, scan_tree: Callable[..., Scan]) -> Scan:
    clients = (
        FETCH_SPEC,
        ClientSpec(kind="instance", package="axios", export="default"),
        ClientSpec(kind="call", module="frontend/lib/api.ts", export="request", url_arg=0),
        ClientSpec(kind="call", module="frontend/lib/made.ts", export="api", url_arg=0, base_path="/v1"),
    )
    tree = {
        "tsconfig.json": TSCONFIG,
        "package.json": request.param,
        "lib/api.ts": "export const request = (url: string) => fetch(url);\n",
        "lib/made.ts": "function make(base: string) {\n  return (url: string) => fetch(base + url);\n}\n"
        'export const api = make("/v1");\n',
        **{f"app/use{n}.ts": f"{_AXIOS_HEAD}{line}\nexport {{}};\n" for n, line in enumerate(AXIOS_USES)},
    }
    return scan_tree(tree, replace(FRONTEND, clients=clients))


@pytest.mark.parametrize("line", AXIOS_USES)
def test_axios_as_written_is_a_row_or_is_said(axios_uses: Scan, line: str) -> None:
    scan = axios_uses
    rows, reason = AXIOS_USES[line]
    file = f"frontend/app/use{list(AXIOS_USES).index(line)}.ts"
    found = [(c["method"], render(u)) for c in scan.calls if c["file"] == file for u in c["urls"]]
    said = [p.message for p in scan.problems if p.file == file]
    assert found == rows, said
    assert [reason in message for message in said] == ([True] if reason else []), said
    assert [p.message for p in scan.problems if p.file and p.file.startswith("frontend/lib/")] == []


# `call` clients with no `base_path` whose own requests add to the URL they are given: `api("/a")` is listed with "/a".
URL_AS_GIVEN = {
    "a path before": 'export const api = (url) => fetch("/v1" + url);',
    "an unread text after": (
        'import qs from "qs";\nexport const api = (url, params) => fetch(url + qs.stringify(params));'
    ),
    "a path from a written member": (
        "const store = { org: 1 };\nexport const setOrg = (o) => { store.org = o; };\n"
        "export const api = (url) => fetch(`/orgs/${store.org}${url}`);"
    ),
    "one path for one run and none for another": (
        'export const api = (url) => {\n  if (globalThis.MOCK) return fetch("/mock" + url);\n  return fetch(url);\n};'
    ),
    "a side request beside a helper": (
        "const send = (url) => fetch(url);\n"
        'export const api = (url) => {\n  if (globalThis.MOCK) return fetch("/mock" + url);\n  return send(url);\n};'
    ),
    "a side request beside a chosen path": (
        'export const api = (url) => {\n  fetch("/log" + url);\n'
        '  return fetch(globalThis.MOCK ? "/mock" + url : url);\n};'
    ),
    "a flag held in a const": (
        "export const api = (url, init = {}) => {\n  const admin = !!init.admin;\n"
        '  return fetch(admin ? "/admin" + url : url, init);\n};'
    ),
}


@pytest.mark.parametrize("source", URL_AS_GIVEN.values(), ids=URL_AS_GIVEN)
def test_a_client_without_base_path_is_listed_with_the_url_it_is_given(
    scan_tree: Callable[..., Scan], source: str
) -> None:
    client = _shape_client("call", "lib/api.js", "api", url_arg=0)
    tree = {"lib/api.js": source + "\n", "use.js": 'import { api } from "./lib/api.js";\napi("/a");\n'}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [render(u) for c in scan.calls if c["file"] == "frontend/use.js" for u in c["urls"]] == ["/a"]
    assert [p.message for p in scan.problems if p.file == "frontend/use.js"] == []


def _exported(body: str) -> str:
    return f"export const api = (url) => {{\n{body}\n}};"


# The end of every `base_path_missing` message.
OR_STRIPPED = 'or `base_path = ""` where something strips that path before the backend (base_path_missing)'

# `call` and `method` clients as `lib/api.js` declares them: the `base_path` the scan asks for, or None.
BASE_PATH_ASKED = {
    "a string before": ('export const api = (url) => fetch("/v1" + url);', "/v1"),
    "a template": ("export function api(url) {\n  return fetch(`/v1${url}`);\n}", "/v1"),
    "a constant": ('const BASE = "/v1";\nexport const api = (url) => fetch(BASE + url);', "/v1"),
    "a local value": (_exported("  const full = `/v1${url}`;\n  return fetch(full);"), "/v1"),
    "an init passed on": (
        (
            "export async function api(url, init = {}) {\n"
            '  return fetch("/v1" + url, { ...init, credentials: "include" });\n}'
        ),
        "/v1",
    ),
    "an instance": ('import http from "axios";\nexport const api = (url) => http.get("/v1" + url);', "/v1"),
    "a client with a base_path": ('import { send } from "./send.js";\nexport const api = (url) => send(url);', "/api"),
    "a class method": (
        'export class Api {\n  request(url) {\n    return fetch("/v1" + url);\n  }\n}\nexport const api = new Api();',
        "/v1",
    ),
    "through a helper": (
        (
            "const send = (url, options) => fetch(url, options);\n"
            "export function api(url, init) {\n  const path = `/v1${url}`;\n  return send(path, init);\n}"
        ),
        "/v1",
    ),
    "the URL as it is": ("export const api = (url) => fetch(url);", None),
    "a query after": ('export const api = (url) => fetch(url + "?x=1");', None),
    "a segment": ("export const api = (url) => fetch(`/v1/${url}`);", None),
    "another service": ('export const api = (url) => fetch("https://x.test" + url);', None),
    # One way it is sent adds nothing, or what it adds cannot be told from the parameter.
    "one of two paths": (
        _exported('  if (globalThis.MOCK) return fetch("/mock" + url);\n  return fetch(url);'),
        None,
    ),
    "a helper beside it": (
        "const send = (url) => fetch(url);\n"
        + _exported('  if (globalThis.MOCK) return fetch("/mock" + url);\n  return send(url);'),
        None,
    ),
    "a retry of itself": (
        (
            "export function api(url, retry = true) {\n"
            '  return fetch("/v1" + url).then((r) => (r.status === 401 && retry ? api(url, false) : r));\n}'
        ),
        "/v1",
    ),
    "a made client": (
        'function make(base) {\n  return (url) => fetch(base + url);\n}\nexport const api = make("/v1");',
        None,
    ),
}


@pytest.mark.parametrize("based", [False, True], ids=["no-base_path", "base_path-set"])
@pytest.mark.parametrize("name", BASE_PATH_ASKED)
def test_a_client_that_lacks_its_base_path_is_named_once(
    scan_tree: Callable[..., Scan], name: str, based: bool
) -> None:
    source, asked = BASE_PATH_ASKED[name]
    if based and asked is None:
        pytest.skip("no base_path to set")
    method = name == "a class method"
    extra: ClientFields = {
        "url_arg": 0,
        **({"base_path": asked} if based else {}),
        **({"member": "request"} if method else {}),
    }
    client = _shape_client("method" if method else "call", "lib/api.js", "Api" if method else "api", **extra)
    others = (
        ClientSpec(kind="instance", package="axios", export="default"),
        _shape_client("call", "lib/send.js", "send", url_arg=0, base_path="/api"),
    )
    call = f'import {{ api }} from "./lib/api.js";\napi{".request" if method else ""}("/a");\n'
    tree = {"lib/api.js": source + "\n", "lib/send.js": "export const send = (url) => fetch(`/api${url}`);\n"}
    tree |= {"use.js": call, "package.json": '{"dependencies":{"axios":"1"}}\n'}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client, *others)))
    said = [p for p in scan.problems if "(base_path_missing)" in p.message]
    url = f"{asked}/a" if based else "/a"
    assert [render(u) for c in scan.calls if c["file"] == "frontend/use.js" for u in c["urls"]] == [url]
    if asked is None or based:
        assert said == []
    else:
        [problem] = said
        assert (problem.file, problem.kind) == ("frontend/lib/api.js", "unresolved_frontend_path")
        assert f'so its calls are listed without it: add base_path = "{asked}", {OR_STRIPPED}' in problem.message


@pytest.mark.parametrize("base_path", [None, "", "/"], ids=["not-set", "empty", "a-slash"])
@pytest.mark.parametrize("kind", ["call", "method"])
def test_only_a_base_path_that_is_not_set_is_asked_for(
    scan_tree: Callable[..., Scan], kind: ClientKind, base_path: str | None
) -> None:
    source = {
        "call": 'export const api = (url) => fetch("/v1" + url);',
        "method": (
            'export class Api {\n  request(url) {\n    return fetch("/v1" + url);\n  }\n}\n'
            "export const api = new Api();"
        ),
    }[kind]
    extra: MemberFields = {"member": "request"} if kind == "method" else {}
    client = _shape_client(
        kind, "lib/api.js", "api" if kind == "call" else "Api", url_arg=0, base_path=base_path, **extra
    )
    call = f'import {{ api }} from "./lib/api.js";\napi{".request" if kind == "method" else ""}("/a");\n'
    scan = scan_tree({"lib/api.js": source + "\n", "use.js": call}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [render(u) for c in scan.calls if c["file"] == "frontend/use.js" for u in c["urls"]] == ["/a"]
    said = [p.message for p in scan.problems if "(base_path_missing)" in p.message]
    assert [f'add base_path = "/v1", {OR_STRIPPED}' in m for m in said] == ([True] if base_path is None else [])


_V1_SENDER = '(u) => fetch("/v1" + u)'
# The ways CommonJS exports a client `api`.
COMMONJS_CLIENTS = {
    "exports": f"exports.api = {_V1_SENDER};",
    "exports-function": 'exports.api = function (u) {\n  return fetch("/v1" + u);\n};',
    "module-exports-member": f"module.exports.api = {_V1_SENDER};",
    "exports-twice-named": f"exports.other = exports.api = {_V1_SENDER};",
    "exports-wrapped": f"const memo = (f) => f;\nexports.api = memo({_V1_SENDER});",
    "literal": f"module.exports = {{ api: {_V1_SENDER} }};",
    "literal-method": 'module.exports = {\n  api(u) {\n    return fetch("/v1" + u);\n  },\n};',
    "literal-shorthand": f"const api = {_V1_SENDER};\nmodule.exports = {{ api }};",
    "literal-renamed": f"const send = {_V1_SENDER};\nmodule.exports = {{ api: send }};",
    "literal-wrapped": f"const memo = (f) => f;\nmodule.exports = {{ api: memo({_V1_SENDER}) }};",
}
COMMONJS_USES = {
    "destructured": 'const { api } = require("./lib/api.js");\napi("/a");\n',
    "member": 'const lib = require("./lib/api.js");\nlib.api("/a");\n',
    "imported": 'import { api } from "./lib/api.js";\napi("/a");\n',
}


@pytest.mark.parametrize("base_path", [None, "/v1"], ids=["no-base_path", "base_path-set"])
@pytest.mark.parametrize("use", COMMONJS_USES)
@pytest.mark.parametrize("name", COMMONJS_CLIENTS)
def test_a_commonjs_client_is_read_and_asked_for_its_base_path(
    scan_tree: Callable[..., Scan], name: str, use: str, base_path: str | None
) -> None:
    client = _shape_client("call", "lib/api.js", "api", url_arg=0, base_path=base_path)
    tree = {"lib/api.js": COMMONJS_CLIENTS[name] + "\n", "use.js": COMMONJS_USES[use]}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    rows = [render(u) for c in scan.calls if c["file"] == "frontend/use.js" for u in c["urls"]]
    assert rows == [f"{base_path or ''}/a"], scan.problems
    assert _asked(scan.problems) == ({} if base_path else {"api": "/v1"})
    # The request the client makes is read where the client is called, not as a call of its own.
    if base_path:
        assert [c["file"] for c in scan.calls] == ["frontend/use.js"]


_AXIOS = 'import axios from "axios";\n'
# What the clients of `lib/api.js` send their URLs through: the clients configured, and the `base_path` each is asked
# for, "?" where no value is named. A client left out of the second map is asked for nothing.
PATHS_UNDER: dict[str, tuple[str, tuple[str, ...], dict[str, str]]] = {
    "two layers": (
        'export const base = (u) => fetch("/api" + u);\nexport const api = (u) => base("/admin" + u);',
        ("base", "api"),
        {"base": "/api", "api": "/api/admin"},
    ),
    "three layers": (
        (
            'export const base = (u) => fetch("/api" + u);\nexport const mid = (u) => base("/v1" + u);\n'
            'export const api = (u) => mid("/admin" + u);'
        ),
        ("base", "mid", "api"),
        {"base": "/api", "mid": "/api/v1", "api": "/api/v1/admin"},
    ),
    "a layer that adds nothing": (
        'export const base = (u) => fetch("/api" + u);\nexport const api = (u) => base(u);',
        ("base", "api"),
        {"base": "/api", "api": "/api"},
    ),
    "only the outer client configured": (
        'export const base = (u) => fetch("/api" + u);\nexport const api = (u) => base("/admin" + u);',
        ("api",),
        {"api": "/api/admin"},
    ),
    "a helper": (
        'const send = (u) => fetch("/api" + u);\nexport const api = (u) => send("/admin" + u);',
        ("api",),
        {"api": "/api/admin"},
    ),
    "a helper that takes the URL second": (
        'const send = (method, u) => fetch("/api" + u, { method });\nexport const api = (u) => send("GET", u);',
        ("api",),
        {"api": "/api"},
    ),
    "a `.call` of fetch": (
        'export const api = (u) => fetch.call(globalThis, "/api" + u);',
        ("api",),
        {"api": "/api"},
    ),
    "a Request": (
        'export const api = (u) => fetch(new Request("/api" + u));',
        ("api",),
        {"api": "/api"},
    ),
    "axios.create with a baseURL": (
        _AXIOS + 'const http = axios.create({ baseURL: "/api/" });\nexport const api = (u) => http.get("/v1" + u);',
        ("api",),
        {"api": "/api/v1"},
    ),
    "a baseURL held in a const": (
        _AXIOS + 'const BASE = "/api";\nconst http = axios.create({ baseURL: BASE });\n'
        "export const api = (u) => http.get(u);",
        ("api",),
        {"api": "/api"},
    ),
    "an instance made where it is used": (
        _AXIOS + 'export const api = (u) => axios.create({ baseURL: "/api" }).get("/v1" + u);',
        ("api",),
        {"api": "/api/v1"},
    ),
    "a configured instance with a baseURL": (
        _AXIOS
        + 'export const http = axios.create({ baseURL: "/api" });\nexport const api = (u) => http.get("/v1" + u);',
        ("http", "api"),
        {"api": "/api/v1"},
    ),
    "an instance with no baseURL": (
        _AXIOS + 'const http = axios.create({ timeout: 1 });\nexport const api = (u) => http.get("/v1" + u);',
        ("api",),
        {"api": "/v1"},
    ),
    "a baseURL that cannot be read": (
        _AXIOS
        + 'const http = axios.create({ baseURL: globalThis.API });\nexport const api = (u) => http.get("/v1" + u);',
        ("api",),
        {"api": "?"},
    ),
    "a baseURL that cannot be read and no path of its own": (
        _AXIOS + "const http = axios.create({ baseURL: globalThis.API });\nexport const api = (u) => http.get(u);",
        ("api",),
        {},
    ),
    "a baseURL of another host": (
        _AXIOS
        + 'const http = axios.create({ baseURL: "https://x.test" });\nexport const api = (u) => http.get("/v1" + u);',
        ("api",),
        {"api": "?"},
    ),
    "a baseURL written later": (
        _AXIOS + 'axios.defaults.baseURL = "/api";\nexport const api = (u) => axios.get("/v1" + u);',
        ("api",),
        {"api": "?"},
    ),
    "a configured instance written as an object": (
        'export const http = { get: (u) => fetch("/api" + u) };\nexport const api = (u) => http.get("/admin" + u);',
        ("http", "api"),
        {"api": "/api/admin"},
    ),
    "a client under it that chooses its path": (
        (
            'export const base = (u) => fetch(globalThis.MOCK ? "/mock" + u : u);\n'
            'export const api = (u) => base("/admin" + u);'
        ),
        ("base", "api"),
        {"api": "differ"},
    ),
    "a helper under it that chooses its path": (
        'const send = (u) => fetch(globalThis.MOCK ? "/mock" + u : u);\nexport const api = (u) => send("/admin" + u);',
        ("api",),
        {"api": "differ"},
    ),
    "a path before both ways": (
        'export const api = (u) => (globalThis.MOCK ? fetch("/mock" + u) : fetch("/v1" + u));',
        ("api",),
        {"api": "differ"},
    ),
    "two clients under it that add different paths": (
        (
            'export const admin = (u) => fetch("/admin" + u);\nexport const plain = (u) => fetch("/api" + u);\n'
            "export const api = (u) => (globalThis.ADMIN ? admin(u) : plain(u));"
        ),
        ("admin", "plain", "api"),
        {"admin": "/admin", "plain": "/api", "api": "differ"},
    ),
    "a path before different paths": (
        (
            'const send = (u) => (globalThis.ADMIN ? fetch("/admin" + u) : fetch("/api" + u));\n'
            'export const api = (u) => send("/v1" + u);'
        ),
        ("api",),
        {"api": "differ"},
    ),
    "one path and one that cannot be read": (
        _AXIOS + "const http = axios.create({ baseURL: globalThis.API });\n"
        'export const api = (u) => (globalThis.ADMIN ? http.get("/admin" + u) : fetch("/api" + u));',
        ("api",),
        {"api": "?"},
    ),
    "a call of itself that adds a path": (
        'export const api = (u, n) => (n ? api("/x" + u, n - 1) : fetch("/v1" + u));',
        ("api",),
        {"api": "?"},
    ),
    "helpers that call each other": (
        (
            'const a = (u, n) => (n ? b(u, n - 1) : fetch("/v1" + u));\nconst b = (u, n) => a(u, n);\n'
            "export const api = (u) => b(u, 1);"
        ),
        ("api",),
        {"api": "/v1"},
    ),
    "a package's function": (
        'import { send } from "some-lib";\nexport const api = (u) => send("/admin" + u);',
        ("api",),
        {},
    ),
    "a helper that makes no request": (
        'const log = (u) => console.log(u);\nexport const api = (u) => {\n  log("/admin" + u);\n  return fetch(u);\n};',
        ("api",),
        {},
    ),
}


# The end of the message where no one `base_path` fits.
NONE_FITS = 'give each path a client of its own, or set `base_path = ""` to have the calls read as given'


def _asked(problems: list[Problem]) -> dict[str, str]:
    """The ``base_path`` each client is asked for, "?" where the message names no value, "differ" where it says that
    no one value fits.
    """
    found = {}
    for problem in problems:
        if "(base_path_missing)" not in problem.message:
            continue
        client = problem.message.split(": ")[1]
        assert client not in found
        if problem.message.endswith(f"{NONE_FITS} (base_path_missing)"):
            assert (
                "puts different paths before its URL, so no one base_path fits all of its requests" in problem.message
            )
            found[client] = "differ"
            continue
        assert problem.message.endswith(f", {OR_STRIPPED}")
        named = re.search(r'add base_path = "([^"]*)", ', problem.message)
        assert named or "add base_path with the whole path, " in problem.message
        found[client] = named.group(1) if named else "?"
    return found


def _layered(source: str, clients: Iterable[ClientSpec], fetch: bool) -> tuple[dict[str, str], FrontendConfig]:
    tree = {"lib/api.js": source + "\n", "package.json": '{"dependencies":{"axios":"1","some-lib":"1"}}\n'}
    use = 'import { api } from "./lib/api.js";\napi("/a");\n'
    configured = (FETCH_SPEC, *clients) if fetch else tuple(clients)
    return {**tree, "use.js": use}, replace(JS_FRONTEND, clients=configured)


class PathFields(TypedDict, total=False, closed=True):
    base_path: str | None


class MemberFields(TypedDict, total=False, closed=True):
    member: str


class ClientFields(TypedDict, total=False, closed=True):
    url_arg: int
    init_arg: int
    options_arg: int
    url_property: str
    base_path: str | None
    member: str


def _under_client(name: str, **extra: Unpack[PathFields]) -> ClientSpec:
    if name == "http":
        return _shape_client("instance", "lib/api.js", name, **extra)
    return _shape_client("call", "lib/api.js", name, url_arg=0, **extra)


@pytest.mark.parametrize("order", [1, -1], ids=["listed", "reversed"])
@pytest.mark.parametrize("fetch", [True, False], ids=["fetch-configured", "fetch-not"])
@pytest.mark.parametrize("name", PATHS_UNDER)
def test_a_missing_base_path_names_the_whole_path_or_none(
    scan_tree: Callable[..., Scan], name: str, fetch: bool, order: int
) -> None:
    source, clients, asked = PATHS_UNDER[name]
    scan = scan_tree(*_layered(source, [_under_client(c) for c in clients][::order], fetch))
    assert _asked(scan.problems) == asked
    assert [render(u) for c in scan.calls if c["file"] == "frontend/use.js" for u in c["urls"]] == ["/a"]


# What holds `fetch`: what is declared beside the client, what its class declares, and what is called.
HELD_BY = {
    "variable": ("const send = fetch;", "", "send"),
    "object-member": ("const o = { go: fetch };", "", "o.go"),
    "another-class-field": ("class H { f = fetch.bind(globalThis); }\nconst h = new H();", "", "h.f"),
    "field": ("", "f = fetch;", "this.f"),
    "bound-field": ("", "f = fetch.bind(globalThis);", "this.f"),
    "private-field": ("", "#f = globalThis.fetch.bind(globalThis);", "this.#f"),
    "parameter-property": ("", "constructor(private f = fetch) {}", "this.f"),
    "parameter-given-to-a-field": ("", "f: typeof fetch;\n  constructor(f = fetch) { this.f = f; }", "this.f"),
}
_TWO = "import { api } from '../lib/api';\napi('/a');\napi('/b', { method: 'DELETE' });"
_TWO_METHODS = {"/a": "GET", "/b": "DELETE"}
# Each form of client: its source around the FIELDS of a class and what it SENDS, what it is configured as, what its
# callers write, the methods they state and whether it is asked for a `base_path`.
HOLDING_CLIENTS = {
    "call": (
        "export const api = (u: string, i?: RequestInit) => SEND;",
        ClientSpec(kind="call", module="frontend/lib/api.ts", export="api", url_arg=0, init_arg=1),
        _TWO,
        _TWO_METHODS,
        True,
    ),
    "method": (
        "export class Api {\n  FIELDS\n  request(u: string, i?: RequestInit) { return SEND; }\n}",
        ClientSpec(kind="method", module="frontend/lib/api.ts", export="Api", member="request", url_arg=0, init_arg=1),
        (
            "import { Api } from '../lib/api';\nconst a = new Api();\na.request('/a');\n"
            "a.request('/b', { method: 'DELETE' });"
        ),
        _TWO_METHODS,
        True,
    ),
    "options": (
        "export const api = ({ url: u, ...i }: RequestInit & { url: string }) => SEND;",
        ClientSpec(
            kind="options",
            module="frontend/lib/api.ts",
            export="api",
            options_arg=0,
            url_property="url",
            method_property="method",
        ),
        "import { api } from '../lib/api';\napi({ url: '/a' });\napi({ url: '/b', method: 'DELETE' });",
        _TWO_METHODS,
        False,
    ),
    "instance": (
        "export const api = { request: ({ url: u, ...i }: RequestInit & { url: string }) => SEND };",
        ClientSpec(kind="instance", module="frontend/lib/api.ts", export="api"),
        "import { api } from '../lib/api';\napi.request({ url: '/a' });\napi.request({ url: '/b', method: 'DELETE' });",
        _TWO_METHODS,
        False,
    ),
}
# What the client sends through the holder.
HELD_SENDS = {
    "kept": "CALLEE(u, i)",
    "prefixed": "CALLEE(`/v1${u}`, i)",
    "forced": "CALLEE(u, { ...i, method: 'PUT' })",
}


@pytest.mark.parametrize("fetch", [True, False], ids=["fetch-configured", "fetch-not"])
@pytest.mark.parametrize("sends", HELD_SENDS)
@pytest.mark.parametrize(
    ("form", "holder"),
    [(form, holder) for form in HOLDING_CLIENTS for holder, held in HELD_BY.items() if form == "method" or not held[1]],
)
def test_a_held_fetch_is_a_clients_request_whether_or_not_fetch_is_configured(
    scan_tree: Callable[..., Scan], form: str, holder: str, sends: str, fetch: bool
) -> None:
    beside, fields, callee = HELD_BY[holder]
    source, client, calls, methods, asks = HOLDING_CLIENTS[form]
    source = source.replace("FIELDS", fields).replace("SEND", HELD_SENDS[sends].replace("CALLEE", callee))
    # A request through the holder that no client makes.
    if fields:
        source = source.removesuffix("}") + f"  ping() {{ return {callee}('/other'); }}\n}}"
        outside = ""
    else:
        outside = f"export const ping = () => {callee}('/other');\n"
    tree = {"tsconfig.json": TSCONFIG, "lib/api.ts": f"{beside}\n{source}\n{outside}", "app/use.ts": f"{calls}\n"}
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC, client) if fetch else (client,)))
    rows = {render(u): c["method"] for c in scan.calls if c["file"] == "frontend/app/use.ts" for u in c["urls"]}
    assert rows == (dict.fromkeys(methods, "UNKNOWN") if sends == "forced" else methods)
    named = "Api.request" if form == "method" else "api"
    assert _asked(scan.problems) == ({named: "/v1"} if sends == "prefixed" and asks else {})
    elsewhere = [c for c in scan.calls if c["file"] == "frontend/lib/api.ts"]
    unsure = [p for p in scan.problems if "(fetch_uncertain)" in p.message]
    assert bool(elsewhere or unsure) is fetch, (elsewhere, unsure)


@pytest.mark.parametrize("fetch", [True, False], ids=["fetch-configured", "fetch-not"])
@pytest.mark.parametrize(
    "name", [n for n, case in PATHS_UNDER.items() if case[2] and not {"?", "differ"} & set(case[2].values())]
)
def test_the_base_paths_named_are_the_ones_the_rows_need(
    scan_tree: Callable[..., Scan], name: str, fetch: bool
) -> None:
    source, clients, asked = PATHS_UNDER[name]
    specs = [_under_client(c, base_path=asked[c]) if c in asked else _under_client(c) for c in clients]
    scan = scan_tree(*_layered(source, specs, fetch))
    assert _asked(scan.problems) == {}
    rows = [render(u) for c in scan.calls if c["file"] == "frontend/use.js" for u in c["urls"]]
    assert rows == [asked["api"] + "/a"]


@pytest.mark.parametrize(("under", "asked"), [("/api", "/api/admin"), ("", "/admin")], ids=["a-path", "empty"])
def test_the_base_path_of_a_client_under_is_part_of_the_one_asked_for(
    scan_tree: Callable[..., Scan], under: str, asked: str
) -> None:
    source = 'export const base = (u) => fetch(u);\nexport const api = (u) => base("/admin" + u);'
    scan = scan_tree(*_layered(source, [_under_client("base", base_path=under), _under_client("api")], True))
    assert _asked(scan.problems) == {"api": asked}


@pytest.mark.parametrize("order", [1, -1], ids=["listed", "reversed"])
def test_a_function_two_clients_name_is_asked_for_once_by_the_first_name(
    scan_tree: Callable[..., Scan], order: int
) -> None:
    source = 'const send = (u) => fetch("/v1" + u);\nexport { send as zed, send as api };'
    scan = scan_tree(*_layered(source, [_under_client("zed"), _under_client("api")][::order], True))
    assert _asked(scan.problems) == {"api": "/v1"}


@pytest.mark.parametrize("order", [1, -1], ids=["listed", "reversed"])
def test_a_client_under_that_two_clients_name_has_the_base_path_one_of_them_sets(
    scan_tree: Callable[..., Scan], order: int
) -> None:
    source = (
        "const send = (u) => fetch(u);\nexport { send as zed, send as base };\n"
        'export const api = (u) => send("/admin" + u);'
    )
    under = [_under_client("zed", base_path="/api"), _under_client("base")][::order]
    scan = scan_tree(*_layered(source, [*under, _under_client("api")], True))
    assert _asked(scan.problems) == {"api": "/api/admin"}


_OVER = 'export const api = (u) => http.get("/v1" + u);\n'
_BASED = '.create({ baseURL: "/api" });\n'
# What gives the axios instance `http` under the client `api`.
INSTANCES_UNDER = {
    "a default import": {"lib/api.js": f"{_AXIOS}const http = axios{_BASED}"},
    "a namespace import": {"lib/api.js": f'import * as axios from "axios";\nconst http = axios{_BASED}'},
    "a namespace's default": {"lib/api.js": f'import * as ns from "axios";\nconst http = ns.default{_BASED}'},
    "a require": {"lib/api.js": f'const http = require("axios"){_BASED}'},
    "a require's default": {"lib/api.js": f'const http = require("axios").default{_BASED}'},
    "a default held in a const": {"lib/api.js": f'const axios = require("axios").default;\nconst http = axios{_BASED}'},
    "a default destructured": {
        "lib/api.js": f'const {{ default: axios }} = require("axios");\nconst http = axios{_BASED}'
    },
    "one made from it": {
        "lib/api.js": f"{_AXIOS}const base = axios{_BASED}const http = base.create({{ timeout: 1 }});\n"
    },
    "an exports member": {
        "lib/http.js": f'exports.http = require("axios"){_BASED}',
        "lib/api.js": 'import { http } from "./http.js";\n',
    },
    "a default export": {
        "lib/http.js": f"{_AXIOS}export default axios{_BASED}",
        "lib/api.js": 'import http from "./http.js";\n',
    },
    "a whole module.exports": {
        "lib/http.js": f'module.exports = require("axios"){_BASED}',
        "lib/api.js": 'const http = require("./http.js");\n',
    },
}


@pytest.mark.parametrize("name", INSTANCES_UNDER)
def test_the_base_url_of_an_instance_is_read_however_it_was_made(scan_tree: Callable[..., Scan], name: str) -> None:
    files = INSTANCES_UNDER[name]
    tree = files | {
        "lib/api.js": files["lib/api.js"] + _OVER,
        "use.js": 'import { api } from "./lib/api.js";\napi("/a");\n',
    }
    tree |= {"package.json": '{"dependencies":{"axios":"1"}}\n'}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, _under_client("api"))))
    assert _asked(scan.problems) == {"api": "/api/v1"}


def test_the_default_frontend_walk_covers_only_git_visible_files(
    tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    call_in = 'import { apiFetch } from "../lib/api";\nexport const go = () => apiFetch("/x");\n'
    write_tree(tmp_path, base_tree(**{"app/seen.ts": call_in, "generated/hidden.ts": call_in}))
    (tmp_path / ".gitignore").write_text("frontend/generated/\n", encoding="utf-8")
    scan = route_map.scan_frontend(tmp_path, FRONTEND, typescript_toolchain)
    assert isinstance(scan, route_map.FrontendScan)
    assert {c["file"] for c in scan.calls} == {"frontend/app/seen.ts"}


def _shape_client(kind: ClientKind, module: str, export: str, **extra: Unpack[ClientFields]) -> ClientSpec:
    return ClientSpec(kind=kind, module=f"frontend/{module}", export=export, **extra)


_WRITES_THE_INIT = (
    "export function apiJson(p: string, init: RequestInit) { init.method = 'PUT'; return fetch(p, init); }\n"
)
_POSTS = 'import { apiJson } from "./gen";\nexport const q = () => apiJson("/a", { method: "POST" });\n'
_CALLS = _shape_client("call", "app/gen.ts", "apiJson", url_arg=0, init_arg=1)
_MEMBER = _shape_client("method", "app/gen.ts", "Api", member="request", url_arg=0)


class _Hidden(NamedTuple):
    client: ClientSpec
    files: dict[str, str]  # the client's own, under app/: ignored together
    caller: str


_HIDDEN_CLIENTS = {
    "drops-the-init": _Hidden(_CALLS, {"gen.ts": "export const apiJson = (p: string) => fetch(p);\n"}, _POSTS),
    "writes-the-init": _Hidden(_CALLS, {"gen.ts": _WRITES_THE_INIT}, _POSTS),
    "writes-it-in-a-helper-file": _Hidden(
        _CALLS,
        {
            "gen.ts": (
                'import { prep } from "./prep";\n'
                "export function apiJson(p: string, init: RequestInit) { prep(init); return fetch(p, init); }\n"
            ),
            "prep.ts": "export const prep = (o: RequestInit) => { o.method = 'PUT'; };\n",
        },
        _POSTS,
    ),
    "re-exported": _Hidden(_CALLS, {"gen.ts": 'export * from "./core";\n', "core.ts": _WRITES_THE_INIT}, _POSTS),
    "subclassed": _Hidden(
        _MEMBER,
        {
            "gen.ts": (
                "export class Api { request(p: string) { return fetch(p); } }\n"
                "class Loud extends Api { request(p: string) { return fetch(p, { method: 'PUT' }); } }\n"
                "export const api: Api = new Loud();\n"
            )
        },
        'import { api } from "./gen";\nexport const q = () => api.request("/a");\n',
    ),
    "static-and-instance": _Hidden(
        _MEMBER,
        {"gen.ts": "export class Api { request(p: string) {} static request(p: string) {} }\n"},
        'import { Api } from "./gen";\nexport const q = () => new Api().request("/a");\n',
    ),
    "called-by-other-names": _Hidden(
        _CALLS,
        {"gen.ts": "export const apiJson = (p: string) => fetch(p);\nexport { apiJson as send };\n"},
        'import { send } from "./gen";\nexport const q = () => send("/a");\n',
    ),
    "subclassed-beside": _Hidden(
        _MEMBER,
        {
            "gen.ts": "export class Api { request(p: string) { return fetch(p); } }\n",
            "core.ts": (
                'import { Api } from "./gen";\n'
                "class Loud extends Api { request(p: string) { return fetch(p, { method: 'PUT' }); } }\n"
                "export const api: Api = new Loud();\n"
            ),
        },
        'import { api } from "./core";\nexport const q = () => api.request("/a");\n',
    ),
    "re-exported-beside": _Hidden(
        _CALLS,
        {
            "gen.ts": "export const apiJson = (p: string) => fetch(p);\n",
            "beside.ts": 'export { apiJson as send } from "./gen";\n',
        },
        'import { send } from "./beside";\nexport const q = () => send("/a");\n',
    ),
    "required-helper": _Hidden(
        _CALLS,
        {
            "gen.ts": (
                "declare const require: (name: string) => any;\n"
                'const { prep } = require("./prep");\n'
                "export function apiJson(p: string, init: RequestInit) { prep(init); return fetch(p, init); }\n"
            ),
            "prep.ts": "exports.prep = (o: RequestInit) => { o.method = 'PUT'; };\n",
        },
        _POSTS,
    ),
    "base-path-missing": _Hidden(
        _CALLS,
        {"gen.ts": "export const apiJson = (p: string) => fetch(`/api${p}`);\n"},
        'import { apiJson } from "./gen";\nexport const q = () => apiJson("/a");\n',
    ),
}


def _said(scan: Scan) -> tuple[list[tuple[int, str, list[str]]], list[tuple[str, str | None, str]]]:
    calls = [
        (c["line"], c["method"], [render(u) for u in c["urls"]]) for c in scan.calls if c["file"].endswith("/a.ts")
    ]
    return calls, sorted((p.kind, p.file, p.message) for p in scan.problems if p.kind != "unscanned_import")


@pytest.mark.parametrize("name", _HIDDEN_CLIENTS)
def test_a_gitignored_client_module_says_the_same_of_its_callers(scan_tree: Callable[..., Scan], name: str) -> None:
    client, files, caller = _HIDDEN_CLIENTS[name]
    tree = {"tsconfig.json": TSCONFIG, "app/a.ts": caller} | {f"app/{rel}": text for rel, text in files.items()}
    frontend = replace(FRONTEND, clients=(client,))
    tracked = _said(scan_tree(tree, frontend))
    ignored = _said(scan_tree(tree | {".gitignore": "".join(f"app/{rel}\n" for rel in files)}, frontend))
    assert any(tracked)
    assert ignored == tracked


_DOUBLES = {
    "a-subclass": "class Fake extends Api { request(p: string) { return fetch(p, { method: 'PUT' }); } }\n",
    "a-replaced-member": "api.request = async (p: string) => fetch(p, { method: 'PUT' });\n",
}


@pytest.mark.parametrize("name", _DOUBLES)
def test_a_gitignored_test_double_takes_nothing_from_the_applications_calls(
    scan_tree: Callable[..., Scan], name: str
) -> None:
    tree = {
        "tsconfig.json": TSCONFIG,
        "app/a.ts": 'import { api } from "./gen";\nexport const q = () => api.request("/a");\n',
        "app/gen.ts": (
            "export class Api { request(p: string) { return fetch(p); } }\nexport const api: Api = new Api();\n"
        ),
        "app/x.test.ts": 'import "./tests/generated/fake";\n',
        "app/tests/generated/fake.ts": 'import { Api, api } from "../../gen";\n' + _DOUBLES[name],
    }
    frontend = replace(FRONTEND, clients=(_MEMBER,))
    tracked = _said(scan_tree(tree, frontend))
    ignored = _said(scan_tree(tree | {".gitignore": "app/tests/generated/\n"}, frontend))
    assert [(method, urls) for _, method, urls in ignored[0]] == [("GET", ["/a"])]
    assert ignored == tracked


def test_a_missing_instance_module_or_export_is_a_diagnostic(scan_tree: Callable[..., Scan]) -> None:
    base = {"tsconfig.json": TSCONFIG, "app/a.ts": "export const a = 1;\n"}
    scan = scan_tree({**base}, INSTANCES)
    assert [p.file for p in scan.kinds("frontend_client_module_missing")] == ["frontend/lib/http.ts"]
    scan = scan_tree({**base, "lib/http.ts": "export const other = 1;\n"}, INSTANCES)
    [missing] = scan.kinds("frontend_client_module_missing")
    assert (
        missing.message == "frontend/lib/http.ts: client api is not declared in the module, so its calls were not found"
    )


def test_a_module_given_relative_to_the_frontend_names_the_repository_relative_path(
    scan_tree: Callable[..., Scan],
) -> None:
    relative = parse_config(
        MINIMAL_CONFIG + INSTANCE_CONFIG.replace('"frontend/lib/http.ts"', '"lib/http.ts"')
    ).require_frontend()
    base = {"tsconfig.json": TSCONFIG, "app/a.ts": "export const a = 1;\n"}
    [missing] = scan_tree({**base, "lib/http.ts": HTTP_TS}, relative).kinds("frontend_client_module_missing")
    assert missing.message == (
        "lib/http.ts: API client module not found, so calls to its clients were not found; "
        "did you mean frontend/lib/http.ts? (`module` is repository-relative)"
    )
    plain = "lib/http.ts: API client module not found, so calls to its clients were not found"
    [missing] = scan_tree(base, relative).kinds("frontend_client_module_missing")
    assert missing.message == plain
    ignored = {**base, "lib/http.ts": HTTP_TS, ".gitignore": "lib/http.ts\n"}
    [missing] = scan_tree(ignored, relative).kinds("frontend_client_module_missing")
    assert missing.message == plain


def test_routes_request_carries_the_configured_clients_tsconfig_and_builder_modules(tmp_path: Path) -> None:
    request = route_map.routes_request(tmp_path, INSTANCES, [])
    assert request["repo_root"] == str(tmp_path)
    assert request["frontend_root"] == str(tmp_path / "frontend")
    assert request["tsconfig"] == str(tmp_path / "frontend" / "tsconfig.json")
    assert request["clients"] == [
        {
            "kind": "instance",
            "module": "frontend/lib/http.ts",
            "export": "api",
            "default_method": "GET",
            "base_path": "/api",
        },
        {
            "kind": "global",
            "name": "fetch",
            "url_arg": 0,
            "init_arg": 1,
            "default_method": "GET",
            "same_origin_only": True,
        },
    ]
    assert request["builder_modules"] == ["frontend/lib/http.ts"]
    assert route_map.routes_request(tmp_path, FRONTEND, [])["builder_modules"] == [
        "frontend/lib/api.ts",
        "frontend/lib/utils/download-export.ts",
    ]


def test_a_configured_tsconfig_that_is_missing_is_a_read_failure_naming_it(scan_tree: Callable[..., Scan]) -> None:
    frontend = parse_config(
        MINIMAL_CONFIG.replace("frontend/tsconfig.json", "frontend/tsconfig.app.json") + CLIENTS_CONFIG
    ).require_frontend()
    scan = scan_tree({"lib/api.ts": CLIENTS_TS, "lib/utils/download-export.ts": DOWNLOAD_TS}, frontend)
    [problem] = [p for p in scan.problems if p.step == "read tsconfig"]
    assert (problem.kind, problem.file) == ("read_failed", "frontend/tsconfig.app.json")


def test_missing_client_module_keeps_the_other_clients_and_the_backend(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "tsconfig.json": TSCONFIG,
        "lib/utils/download-export.ts": "export async function downloadExport(o: { url: string }) {}\n",
        "app/a.tsx": 'import { downloadExport } from "@/lib/utils/download-export";\n'
        'export const go = () => downloadExport({ url: "/a/export" });\n',
    }
    scan = scan_tree(tree)
    missing = scan.kinds("frontend_client_module_missing")
    assert [(p.file, p.is_diagnostic) for p in missing] == [("frontend/lib/api.ts", True)]
    assert "frontend/lib/api.ts" in missing[0].message
    result = route_map.build_routes(model(live("GET", "/a/export", 0), live("GET", "/b", 1)), scan.result)
    assert result["complete"] is False
    assert result["summary"]["coverage_pct"] is None
    assert [m["backend"]["path"] for m in result["matches"]] == ["/a/export"]
    assert [r["path"] for r in result["backend_routes"]] == ["/a/export", "/b"]


def test_missing_frontend_root_returns_the_backend_as_partial(
    tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    scan = route_map.scan_frontend(tmp_path, FRONTEND, typescript_toolchain)
    assert isinstance(scan, route_map.FrontendUnavailable)
    result = route_map.build_routes(model(live("GET", "/a", 0)), scan)
    assert result["complete"] is False
    assert result["frontend_calls"] == []
    assert [r["path"] for r in result["backend_only"]] == ["/a"]
    diag = result["diagnostics"][0]
    assert (diag["kind"], diag["file"], diag["missing"]) == ("frontend_unavailable", "frontend", "frontend")
    assert diag["fix"] == (
        "run the analysis from a checkout that has frontend/, or correct frontend.root in the config"
    )
    # The fix travels in its own field, so renderers print it exactly once.
    assert diag["message"] == "frontend: frontend root not found"


def test_a_frontend_without_clients_is_not_scanned_and_claims_no_orphan(tmp_path: Path) -> None:
    def never(*_args: object, **_kwargs: object) -> Never:
        raise AssertionError("the helper ran without a client")

    frontend = parse_config(MINIMAL_CONFIG).require_frontend()
    problem = ts_bridge.ToolchainProblem("runtime_not_found", "node not found", None, ts_bridge.FRONTEND_TS_FIX)
    toolchain = ts_bridge.Toolchain(None, None, None, None, None, None, None, None, problem, (), tmp_path)
    scan = route_map.scan_frontend(tmp_path, frontend, toolchain, run_helper=never)
    assert isinstance(scan, route_map.FrontendUnavailable)
    assert (scan.code, scan.missing, scan.fix) == (ts_bridge.NO_CLIENTS, None, CLIENTS_FIX)
    assert "[[frontend.clients]]" in scan.message
    result = route_map.build_routes(model(live("GET", "/a", 0)), scan)
    assert result["complete"] is False
    assert result["summary"]["coverage_pct"] is None
    assert [d["problem"] for d in result["diagnostics"]] == [ts_bridge.NO_CLIENTS]


@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_cli_unmatched_refuses_without_clients(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, json_flag: list[str]
) -> None:
    repo = no_clients_repo(tmp_path, monkeypatch)
    assert _dump_routes("--unmatched", *json_flag, "--repo-root", repo) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err == (
        "stack-intel: dump routes --unmatched: the frontend could not be analyzed, and backend-only and frontend-only "
        f"lists need both sides: {NO_CLIENTS}. Fix: {CLIENTS_FIX}\n"
    )


def test_cli_dump_without_clients_lists_the_routes_and_no_orphan(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = no_clients_repo(tmp_path, monkeypatch)
    assert _dump_routes("--repo-root", repo) == 2
    out = capsys.readouterr().out
    assert "Backend routes (1)\n  GET     /items  list_items()  [backend/service_backend/main.py:7]\n" in out
    assert f"  Frontend:        not analyzed: {NO_CLIENTS}. Fix: {CLIENTS_FIX}\n" in out
    assert "Backend only" not in out
    assert "Frontend only" not in out
    assert "Matched" not in out
    assert _dump_routes("--json", "--repo-root", repo) == 2
    data = json.loads(capsys.readouterr().out)
    assert (data["backend_only"], data["frontend_only"], data["backend_only_string_referenced"]) == (None, None, None)
    assert data["summary"]["backend_only"] is None
    assert data["summary"]["backend_routes"] == 1
    assert [r["path"] for r in data["backend_routes"]] == ["/items"]


def test_unavailable_toolchain_names_the_missing_piece_and_the_fix(tmp_path: Path) -> None:
    git_init(tmp_path)
    (tmp_path / "frontend").mkdir()
    problem = ts_bridge.ToolchainProblem(
        "typescript_not_found",
        "tools/stack-intel/ts/node_modules/typescript/package.json not found",
        "tools/stack-intel/ts/node_modules/typescript/package.json",
        ts_bridge.FRONTEND_TS_FIX,
    )
    toolchain = ts_bridge.Toolchain(None, None, None, None, None, None, None, None, problem, (), tmp_path)
    scan = route_map.scan_frontend(tmp_path, FRONTEND, toolchain)
    assert isinstance(scan, route_map.FrontendUnavailable)
    diag = scan.diagnostic()
    assert diag.kind == "frontend_unavailable"
    assert diag.file == "tools/stack-intel/ts/node_modules/typescript/package.json"
    assert diag.message == "tools/stack-intel/ts/node_modules/typescript/package.json not found"
    assert scan.code == "typescript_not_found"
    row = diag.as_diagnostic()
    assert (row["missing"], row["fix"]) == (
        "tools/stack-intel/ts/node_modules/typescript/package.json",
        ts_bridge.FRONTEND_TS_FIX,
    )


def test_helper_failure_is_frontend_unavailable_not_a_crash(
    tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    git_init(tmp_path)
    (tmp_path / "frontend").mkdir()

    def broken(*_args: object, **_kwargs: object) -> Never:
        raise ts_bridge.HelperError("routes", "exit", "node exited with code 1: boom")

    scan = route_map.scan_frontend(tmp_path, FRONTEND, typescript_toolchain, run_helper=broken)
    assert isinstance(scan, route_map.FrontendUnavailable)
    # The helper lives outside this fixture repo, so it is named by absolute path.
    assert scan.message.startswith(f"{ts_bridge.HELPER.as_posix()}: ")
    assert "step 'exit'" in scan.message
    assert "boom" in scan.message
    assert (scan.code, scan.missing, scan.fix) == ("helper_failed", None, ts_bridge.HELPER_FIX)


def test_routes_protocol_rejects_a_malformed_request(typescript_toolchain: ts_bridge.Toolchain) -> None:
    request: dict[str, object] = {
        "repo_root": "/nowhere",
        "frontend_root": "/nowhere/frontend",
        "tsconfig": None,
        "files": [],
        "clients": [{"kind": "call", "module": "frontend/lib/api.ts"}],
        "test_rule": {"dirs": [], "name": "$^"},
    }
    with pytest.raises(ts_bridge.HelperError) as err:
        ts_bridge.run_helper(typescript_toolchain, "routes", request, timeout_s=60)
    assert err.value.step == "protocol"
    assert "clients[0].export" in err.value.detail


def test_helper_reports_unreadable_paths_with_the_real_reason(
    tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    """A path the compiler's JSON requests cannot carry (a lone surrogate) and a
    directory named like a source file are each one read failure; the rest of
    the frontend is still scanned.
    """
    write_tree(tmp_path, base_tree())
    problems: list[Problem] = []
    files = iter_source_files(tmp_path / "frontend", TS_SUFFIXES, tmp_path, problems)
    (tmp_path / "frontend" / "app" / "folder.ts").mkdir(parents=True)
    lone = replace(files[0], path=tmp_path / "frontend" / "app" / "bad\udcff.ts", rel="frontend/app/bad\udcff.ts")
    folder = replace(files[0], path=tmp_path / "frontend" / "app" / "folder.ts", rel="frontend/app/folder.ts")
    scan = route_map.scan_frontend(tmp_path, FRONTEND, typescript_toolchain, [*files, lone, folder])
    assert isinstance(scan, route_map.FrontendScan)
    reads = {p.file: p for p in scan.problems if p.kind == "read_failed"}
    assert set(reads) == {"frontend/app/bad\udcff.ts", "frontend/app/folder.ts"}
    assert "EISDIR" in reads["frontend/app/folder.ts"].message


def test_helper_read_failures_and_syntax_errors_are_named_diagnostics(
    tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    write_tree(tmp_path, base_tree("export function broken( {\n", **{"app/ok.ts": "export const x = 1;\n"}))
    problems: list[Problem] = []
    files = iter_source_files(tmp_path / "frontend", TS_SUFFIXES, tmp_path, problems)
    ghost = replace(files[0], path=tmp_path / "frontend" / "app" / "ghost.ts", rel="frontend/app/ghost.ts")
    scan = route_map.scan_frontend(tmp_path, FRONTEND, typescript_toolchain, [*files, ghost])
    assert isinstance(scan, route_map.FrontendScan)
    by_kind = {p.kind: p for p in scan.problems}
    read = by_kind["read_failed"]
    assert (read.file, read.step) == ("frontend/app/ghost.ts", "read file")
    assert "frontend/app/ghost.ts: could not read file" in read.message
    syntax = by_kind["typescript_syntax_error"]
    assert (syntax.file, syntax.step) == ("frontend/lib/api.ts", "parse file")
    assert syntax.message.startswith("TypeScript reported")
    assert "frontend/lib/api.ts" in syntax.message
    assert "recovered tree" in syntax.message


def test_a_per_file_extraction_failure_is_analysis_failed_and_keeps_the_other_files(tmp_path: Path) -> None:
    """The helper catches an exception while reading one file's calls and reports
    it under step "extract calls"; that file's calls are lost, the rest stand.
    """
    page = 'import { apiJson } from "../lib/api";\nexport const a = () => apiJson("/a");\n'
    write_tree(tmp_path, base_tree(**{"app/page.ts": page}))
    files = iter_source_files(tmp_path / "frontend", TS_SUFFIXES, tmp_path, [])
    broken = str(tmp_path / "frontend" / "app" / "page.ts")

    def helper(
        _toolchain: ts_bridge.Toolchain, mode: str, request: dict[str, object], *, timeout_s: float
    ) -> dict[str, object]:
        assert mode == "routes"
        assert request["files"]
        return {
            "protocol": 1,
            "mode": "routes",
            "typescript_version": "7.1.2",
            "calls": [],
            "unresolved": [],
            "limitations": [],
            "missing_client_modules": [],
            "files_failed": [
                {
                    "file": broken,
                    "step": "extract calls",
                    "message": f"{broken}: could not extract calls (RangeError: x)",
                }
            ],
            "timings_ms": {},
        }

    toolchain = ts_bridge.Toolchain(
        "/node", "node", "24.0.0", "path", Path("/ts"), "7.1.2", "env", "7.1.2", None, (), tmp_path
    )
    scan = route_map.scan_frontend(tmp_path, FRONTEND, toolchain, files, run_helper=helper)
    assert isinstance(scan, route_map.FrontendScan)
    [problem] = scan.problems
    assert (problem.kind, problem.category, problem.step, problem.file) == (
        "analysis_failed",
        "content_lost",
        "extract calls",
        "frontend/app/page.ts",
    )
    assert problem.message == "frontend/app/page.ts: could not extract calls (RangeError: x)"
    result = route_map.build_routes(model(live("GET", "/a", 0)), scan)
    assert result["complete"] is False
    assert result["summary"]["coverage_pct"] is None


# Every declaration and pattern that binds a name, or leaves one out: an array pattern's hole is a binding element
# without a name, and an anonymous default function or class has none.
SHAPES = {
    "lib/api.ts": """\
export function apiFetch(url: string, init?: RequestInit) { return fetch(url, init); }
export const download = (o: { url: string }) => fetch(o.url);
export const http = { get: (url: string) => fetch(url) };
export class Api { send(url: string, init?: RequestInit) { return fetch(url, init); } }
""",
    "shapes/patterns.ts": """\
import { useState } from "react";
import { apiFetch, download, http, Api } from "../lib/api";
declare const data: any, key: string, obj: any, map: Map<string, string>;
const [, setOpen] = useState(false);
const [first, , third = 1] = data;
const [, ...tail] = data;
const [[, inner], { deep: [, deeper] }] = data;
const { a = 1, b: { c = 2, ...d } = {}, ...others } = obj;
const { [key]: computed, "quoted": q, 0: zero } = obj;
let [, later] = data;
var [, early] = data;
[, later] = data;
({ a: later } = obj);
function holes([, b]: any, { c: [, d] }: any = {}, ...[, e]: any) { return [b, d, e, fetch("/holes")]; }
const arrow = ([, b]: any = [], { x, ...y }: any = {}) => fetch("/arrow");
for (const [, v] of map) fetch("/for-of");
for (let [, v] = data; v; ) break;
try { fetch("/try"); } catch ([, e]) {}
try {} catch ({ message }) {}
export const [, exported] = data;
export function useIt() { const [, send] = useState(apiFetch); send("/sent"); download({ url: "/d" }); http.get("/h"); \
new Api().send("/m"); apiFetch("/a"); }
""",
    "shapes/anon-fn.ts": """\
export default function () { const [, x] = [1, 2]; return fetch("/anon-fn"); }
""",
    "shapes/anon-async.ts": """\
export default async function () { return fetch("/anon-async"); }
""",
    "shapes/anon-gen.ts": """\
export default function* () { yield fetch("/anon-gen"); }
""",
    "shapes/anon-class.ts": """\
export default class { send(url: string) { return fetch(url); } static { fetch("/anon-static"); } }
""",
    "shapes/anon-class-expr.ts": """\
export const C = class { #x = 1; go() { return fetch("/anon-expr"); } };
export default (class {});
""",
    "shapes/anon-arrow.ts": """\
export default () => fetch("/anon-arrow");
""",
    "shapes/classes.ts": """\
declare const key: string, dec: any;
@dec export class A<T> extends Object {
  static { const [, x] = [1, 2]; fetch("/static-block"); }
  ;
  [index: string]: any;
  [key]() { return fetch("/computed"); }
  ["quoted"] = () => fetch("/quoted");
  0() { return fetch("/numeric"); }
  #secret = 1;
  static #count = 0;
  #hidden() { return fetch("/private"); }
  get #g() { return 1; }
  set value(v) {}
  accessor held = 1;
  @dec method(@dec p: number) { return fetch("/decorated"); }
  constructor(private readonly base: string, public other = fetch) { super(); }
  over(a: string): void;
  over(a: number): void;
  over(a: any) { return fetch("/overload"); }
}
export abstract class B { abstract run(): void; declare x: number; }
export function over(a: string): void;
export function over(a: any) { return fetch("/fn-overload"); }
export class C { constructor(a: string); constructor(a: any) {} }
""",
    "shapes/statements.ts": """\
declare const make: any;
export async function f() {
  using a = make();
  await using b = make();
  label: for (;;) break label;
  if (new.target) {}
  const m = import.meta.url;
  return fetch("/using");
}
export enum E { A, B = "b".length, "c d" = 4 }
export declare const enum F { X }
export namespace N.M { export const x = fetch("/namespace"); export namespace O {} }
declare module "external" { export default function (): void; export class Q {} }
declare global { interface Window { fetchIt: any } }
declare function ambient(this: Window, [, a]: any): void;
export const o = { m() { return fetch("/object-method"); }, [E.A]: 1, get g() { return 1; }, set s(v) {}, async *it() \
{}, 1: 2, "x y": 3 };
export type T<U> = U extends `${infer V}` ? V : never;
export interface I { (a: string): void; new (): I; [k: string]: any; }
export default interface J {}
""",
    "shapes/view.tsx": """\
import * as React from "react";
export default function ({ items: [, second], ...rest }: any) {
  return <>
    <a {...rest} data-x="1" xlink:href="x">{second}{...rest.kids}{/* note */}</a>
    <React.Fragment key="k"><input disabled /></React.Fragment>
    <b onClick={() => fetch("/jsx")} />
  </>;
}
""",
    "shapes/script.js": """\
var [, one] = [1, 2];
function go([, x]) { return fetch("/script"); }
var [[, two]] = three;
""",
    "shapes/common.js": """\
const [, a] = require("./x");
exports.default = function () { return fetch("/cjs"); };
module.exports = class { };
""",
    "shapes/uses.ts": """\
import anon from "./anon-fn";
import Anon from "./anon-class";
import arrow from "./anon-arrow";
import * as ns from "./anon-async";
import cjs = require("./common");
export const run = () => { anon(); new Anon().send("/from-anon"); arrow(); ns.default(); fetch("/uses"); };
""",
}


SHAPE_CLIENTS: dict[str, list[ClientSpec]] = {
    "global": [],
    "call": [_shape_client("call", "lib/api.ts", "apiFetch", url_arg=0, init_arg=1)],
    "options": [_shape_client("options", "lib/api.ts", "download", options_arg=0, url_property="url")],
    "instance": [_shape_client("instance", "lib/api.ts", "http")],
    "method": [_shape_client("method", "lib/api.ts", "Api", member="send", url_arg=0, init_arg=1)],
    "package": [ClientSpec(kind="instance", package="axios", export="default")],
    "anonymous-function": [_shape_client("call", "shapes/anon-fn.ts", "default", url_arg=0)],
    "anonymous-arrow": [_shape_client("call", "shapes/anon-arrow.ts", "default", url_arg=0)],
    "anonymous-class": [_shape_client("method", "shapes/anon-class.ts", "default", member="send", url_arg=0)],
}


@pytest.mark.parametrize("propose", [False, True], ids=["scan", "init"])
@pytest.mark.parametrize("kind", SHAPE_CLIENTS)
def test_no_declaration_or_pattern_shape_fails_a_scan(
    tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain, kind: str, propose: bool
) -> None:
    write_tree(tmp_path, SHAPES)
    frontend = replace(FRONTEND, clients=(FETCH_SPEC, *SHAPE_CLIENTS[kind]))
    scan = Scan(tmp_path, route_map.scan_frontend(tmp_path, frontend, typescript_toolchain, propose_wrappers=propose))
    assert [p.message for p in scan.problems if p.kind == "analysis_failed"] == []
    rows = {render(u) for c in scan.calls for u in c["urls"]}
    assert rows >= {
        *("/anon-arrow", "/anon-async", "/anon-expr", "/anon-gen", "/static-block", "/computed", "/private"),
        *("/decorated", "/overload", "/holes", "/arrow", "/for-of", "/try", "/using", "/jsx", "/cjs", "/uses"),
    }


def test_a_setup_pass_that_fails_for_one_file_names_it_and_keeps_the_rest(
    tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    """A pattern too deep for the walk of every global script's names."""
    deep = "var " + "[" * 40_000 + "x" + "]" * 40_000 + " = y;\n"
    write_tree(tmp_path, {"deep.js": deep, "a.js": 'const u = "/a";\nfetch(u);\n'})
    scan = Scan(tmp_path, route_map.scan_frontend(tmp_path, JS_FRONTEND, typescript_toolchain))
    assert [(p.kind, p.file) for p in scan.problems] == [("analysis_failed", "frontend/deep.js")]
    assert scan.paths("a.js", 2) == ["/a"]


def test_a_condition_that_reads_what_it_decides_does_not_fail_a_scan(
    tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    client = (
        'export function api(url, init) {\n  if (put) init.method = "PUT";\n  const put = init.method === "GET";\n'
        '  if (put) return fetch(url, { method: "POST" });\n  return fetch(url, init);\n}\n'
    )
    write_tree(tmp_path, {"lib/api.js": client, "a.js": 'import { api } from "./lib/api.js";\napi("/a", {});\n'})
    frontend = replace(
        JS_FRONTEND, clients=(FETCH_SPEC, _shape_client("call", "lib/api.js", "api", url_arg=0, init_arg=1))
    )
    scan = Scan(tmp_path, route_map.scan_frontend(tmp_path, frontend, typescript_toolchain))
    assert [(c["line"], c["method"]) for c in scan.calls if c["file"] == "frontend/a.js"] == [(2, "UNKNOWN")]


# What a client does to its copy `c` of the init, under tests of the member it writes, or to constants that read each
# other: reading a test asked for the writes, which asked for the test, until the helper ran out of memory. Each case
# with
# the method of `api("/a")`; a client that runs sends it, and none reads as another method.
ASKED_IN_A_CIRCLE = {
    "a body made again": (
        'if (c.body) c.body = JSON.stringify(c.body);\n  if (c.body && !c.method) c.method = "POST";',
        "GET",
    ),
    "a method under it": ('if (c.body) c.body = JSON.stringify(c.body);\n  if (c.body) c.method = "POST";', "GET"),
    "another member made again": (
        'if (c.json) c.json = JSON.stringify(c.json);\n  if (c.json) c.method = "POST";',
        "GET",
    ),
    "a signal filled": (
        (
            "if (!c.signal) c.signal = AbortSignal.timeout(5);\n  if (c.signal) c.signal = c.signal;\n"
            '  if (c.signal) c.method = "POST";'
        ),
        "UNKNOWN",
    ),
    "headers filled": (
        (
            "if (!c.headers) c.headers = {};\n  if (c.headers) c.headers = { ...c.headers };\n"
            '  if (c.headers) c.method = "POST";'
        ),
        "UNKNOWN",
    ),
    "constants that read each other": (
        'const a = b ? "x" : "";\n  const b = a ? "x" : "";\n  if (a) c.method = "POST";',
        "UNKNOWN",
    ),
    "constants compared with each other": (
        'const a = b === "x";\n  const b = a ? "x" : "y";\n  if (a) c.method = "POST";',
        "UNKNOWN",
    ),
    "inits chosen by each other": (
        'const x = y.method ? init : init;\n  const y = x.method ? init : init;\n  if (x.method) init.method = "POST";',
        "UNKNOWN",
    ),
}


@pytest.mark.parametrize("name", ASKED_IN_A_CIRCLE)
def test_a_question_that_comes_back_to_itself_is_not_decided(
    scan_tree: Callable[..., Scan], monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    neutral = ts_bridge.neutral_environment
    monkeypatch.setattr(
        ts_bridge, "neutral_environment", lambda: {**neutral(), "NODE_OPTIONS": "--max-old-space-size=512"}
    )
    body, method = ASKED_IN_A_CIRCLE[name]
    source = (
        f"export const api = (url, init) => {{\n  const c = {{ ...init }};\n  {body}\n  return fetch(url, c);\n}};\n"
    )
    client = _shape_client("call", "lib/api.js", "api", url_arg=0, init_arg=1)
    tree = {"lib/api.js": source, "use.js": 'import { api } from "./lib/api.js";\napi("/a");\n'}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/use.js"] == [method]


# What a client does before it asks `if (c.body) c.method = "POST"` about its copy `c` of the init, and the method of
# a caller that gives no `json`, as sent with no init and with `{ method: "PUT" }`.
BODY_MADE_FROM_AN_OPTION = {
    "on the copy": ("if (c.json) c.body = JSON.stringify(c.json);", ("GET", "PUT")),
    "tested on the init": ("if (init && init.json) c.body = JSON.stringify(init.json);", ("GET", "PUT")),
    "destructured": (
        "const { json } = c;\n  if (json !== undefined) {\n    c.body = JSON.stringify(json);\n  }",
        ("GET", "PUT"),
    ),
    "the option then deleted": (
        "if (c.json) {\n    c.body = JSON.stringify(c.json);\n    delete c.json;\n  }",
        ("GET", "PUT"),
    ),
    "through another option": (
        "if (c.data) c.json = c.data;\n  if (c.json) c.body = JSON.stringify(c.json);",
        ("GET", "PUT"),
    ),
    "beside another test": ("if (c.json && !c.body) c.body = JSON.stringify(c.json);", ("GET", "PUT")),
    "for every caller": ('c.body = "x";', ("UNKNOWN", "UNKNOWN")),
    "from a value of the client's": ("if (window.json) c.body = window.json;", ("UNKNOWN", "UNKNOWN")),
}


@pytest.mark.parametrize("name", BODY_MADE_FROM_AN_OPTION)
def test_a_write_counts_only_for_a_caller_that_meets_every_condition_above_it(
    scan_tree: Callable[..., Scan], name: str
) -> None:
    write, methods = BODY_MADE_FROM_AN_OPTION[name]
    source = (
        "export const api = (url, init) => {\n  const c = { ...init };\n  "
        f'{write}\n  if (c.body) c.method = "POST";\n  return fetch(url, c);\n}};\n'
    )
    client = _shape_client("call", "lib/api.js", "api", url_arg=0, init_arg=1)
    use = 'import { api } from "./lib/api.js";\napi("/a");\napi("/a", { method: "PUT" });\n'
    scan = scan_tree({"lib/api.js": source, "use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/use.js"] == list(methods)


# What a client hands an inner client whose default init names POST, and the method of its call with no init.
HANDED_TO_AN_INNER_DEFAULT = {
    "init && a copy": ("init && { ...init, x: 1 }", "UNKNOWN"),
    "init && itself": ("init && init", "UNKNOWN"),
    "a copy when there is one": ("init ? { ...init } : undefined", "UNKNOWN"),
    "init || undefined": ("init || undefined", "UNKNOWN"),
    "init ?? undefined": ("init ?? undefined", "UNKNOWN"),
    "the init itself": ("init", "UNKNOWN"),
    "a copy": ("{ ...init }", "GET"),
}


@pytest.mark.parametrize("name", HANDED_TO_AN_INNER_DEFAULT)
def test_an_inner_default_applies_where_no_object_may_be_handed_on(scan_tree: Callable[..., Scan], name: str) -> None:
    handed, method = HANDED_TO_AN_INNER_DEFAULT[name]
    tree = {
        "lib/inner.js": 'export const inner = (url, init = { method: "POST" }) => fetch(url, init);\n',
        "lib/api.js": (
            f'import {{ inner }} from "./inner.js";\nexport const api = (url, init) => inner(url, {handed});\n'
        ),
        "use.js": 'import { api } from "./lib/api.js";\napi("/a");\napi("/a", {});\napi("/a", { method: "PUT" });\n',
    }
    clients = [_shape_client("call", f"lib/{at}.js", at, url_arg=0, init_arg=1) for at in ("api", "inner")]
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, *clients)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/use.js"] == [method, "GET", "PUT"]


# What a client does to its init `init` so that a method is there before it sends it: `D` stands for what it gives a
# caller that names none.
METHOD_KEPT_OR_DEFAULTED = {
    "kept or else": "init.method = init.method || D;",
    "kept unless missing": "init.method = init.method ?? D;",
    "a ternary": 'init.method = init.method ? init.method : init.body ? "POST" : "GET";',
    "under a test of it": "if (!init.method) init.method = D;",
    "or-assigned": "init.method ||= D;",
    "nullish-assigned": "init.method ??= D;",
    "assigned onto it": "Object.assign(init, { method: init.method || D });",
    "in a new object": "init = { ...init, method: init.method || D };",
    "on a copy": (
        '{\n    const c = { ...init };\n    c.method = c.method || (c.body ? "POST" : "GET");\n'
        "    return fetch(url, c);\n  }"
    ),
    "upper-cased": "init.method = (init.method || D).toUpperCase();",
    "through a constant": "const m = init.method || D;\n  init.method = m;",
}


@pytest.mark.parametrize("name", METHOD_KEPT_OR_DEFAULTED)
def test_a_method_the_client_defaults_is_known_for_a_caller_that_sets_none_of_it(
    scan_tree: Callable[..., Scan], name: str
) -> None:
    body = METHOD_KEPT_OR_DEFAULTED[name].replace("D", '(init.body ? "POST" : "GET")')
    source = f"export function api(url, init = {{}}) {{\n  {body}\n  return fetch(url, init);\n}}\n"
    client = _shape_client("call", "lib/api.js", "api", url_arg=0, init_arg=1)
    use = 'import { api } from "./lib/api.js";\napi("/a");\napi("/a", { body: "b" });\napi("/a", { method: "PUT" });\n'
    scan = scan_tree({"lib/api.js": source, "use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/use.js"] == ["GET", "UNKNOWN", "PUT"]


def test_a_method_deleted_before_it_is_defaulted_is_not_the_callers(scan_tree: Callable[..., Scan]) -> None:
    source = (
        'export function api(url, init = {}) {\n  delete init.method;\n  init.method ||= "GET";\n'
        "  return fetch(url, init);\n}\n"
    )
    client = _shape_client("call", "lib/api.js", "api", url_arg=0, init_arg=1)
    use = 'import { api } from "./lib/api.js";\napi("/a");\napi("/a", { method: "PUT" });\n'
    scan = scan_tree({"lib/api.js": source, "use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/use.js"] == ["GET", "UNKNOWN"]


# A wrapper that sends with a configured package, or names a member of a store that has a setter in its URL: reading
# the URL for a client without `base_path` once failed the whole file.
WRAPPERS_THAT_SEND_AS_USUAL = {
    "a package instance": 'import ky from "ky";\nexport function api(url, init) {\n  return ky(url, init);\n}\n',
    "a store with a setter": (
        "export const store = { org: 1 };\nexport const setOrg = (o) => {\n  store.org = o;\n};\n"
        "export const api = (url, init) => fetch(`/orgs/${store.org}${url}`, init);\n"
    ),
}


@pytest.mark.parametrize("name", WRAPPERS_THAT_SEND_AS_USUAL)
def test_a_wrapper_without_base_path_is_listed_and_fails_no_file(scan_tree: Callable[..., Scan], name: str) -> None:
    clients = (
        FETCH_SPEC,
        ClientSpec(kind="instance", package="ky", export="default"),
        _shape_client("call", "lib/api.js", "api", url_arg=0, init_arg=1),
    )
    tree = {
        "lib/api.js": WRAPPERS_THAT_SEND_AS_USUAL[name],
        "use.js": 'import { api } from "./lib/api.js";\napi("/x");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=clients))
    assert [p.message for p in scan.problems if p.kind == "analysis_failed"] == []
    assert [[render(u) for u in c["urls"]] for c in scan.calls if c["file"] == "frontend/use.js"] == [["/x"]]


# A client keeps the init of a GET and makes anything else a PATCH: what stands before the function, the test of
# `method`, and whether it is read.
# What a destructuring assignment in a client takes: the body of `api(url, o = {})`, and the methods of a call that
# names none and of one that names `POST`.
_KEPT, _CHANGED, _DROPPED = ("GET", "POST"), ("UNKNOWN", "UNKNOWN"), ("GET", "UNKNOWN")
_DEFAULTED = ("UNKNOWN", "POST")
_PUT = "{ ...o, method: 'PUT' }"
PATTERN_ASSIGNED = {
    "shorthand": ("let method, body; ({ method, body } = o); return fetch(url, { method, body });", _KEPT),
    "renamed": ("let m; ({ method: m } = o); return fetch(url, { method: m });", _KEPT),
    "quoted-key": ("let m; ({ 'method': m } = o); return fetch(url, { method: m });", _KEPT),
    "default": ("let method; ({ method = 'PUT' } = o); return fetch(url, { method });", _DEFAULTED),
    "renamed-default": ("let m; ({ method: m = 'PUT' } = o); return fetch(url, { method: m });", _DEFAULTED),
    "rest": ("let headers, rest; ({ headers, ...rest } = o); return fetch(url, rest);", _KEPT),
    "rest-takes-method": ("let method, rest; ({ method, ...rest } = o); return fetch(url, rest);", _DROPPED),
    "rest-and-method": ("let method, rest; ({ method, ...rest } = o); return fetch(url, { ...rest, method });", _KEPT),
    "in-a-block": ("{ let method; ({ method } = o); return fetch(url, { method }); }", _KEPT),
    # Not all the variable is given, or not on every call before it is read.
    "under-a-condition": ("let method; if (globalThis.x) ({ method } = o); return fetch(url, { method });", _CHANGED),
    "twice": (
        "let method; ({ method } = o); ({ method } = { method: 'PUT' }); return fetch(url, { method });",
        _CHANGED,
    ),
    "with-a-value": ("let method = 'PUT'; ({ method } = o); return fetch(url, { method });", _CHANGED),
    "read-before": ("let method; const r = fetch(url, { method }); ({ method } = o); return r;", _CHANGED),
    "a-var": ("var method; ({ method } = o); return fetch(url, { method });", _KEPT),
    "a-var-of-a-branch": (
        "if (globalThis.x) { var method; ({ method } = o); } return fetch(url, { method });",
        _CHANGED,
    ),
    "nested": ("let method; ({ init: { method } } = { init: o }); return fetch(url, { method });", _CHANGED),
    "a-written-method": ("let method; [method] = ['PUT']; return fetch(url, { method });", _CHANGED),
    # Assigned again after the pattern, it is read as a declared `method` that is assigned again.
    "then-defaulted": (
        "let method; ({ method } = o); method = method || 'GET'; return fetch(url, { method });",
        _KEPT,
    ),
    "then-recased": (
        "let method; ({ method } = o); method = method?.toUpperCase(); return fetch(url, { method });",
        _KEPT,
    ),
    "then-defaulted-to-another": (
        "let method; ({ method } = o); method ||= 'PUT'; return fetch(url, { method });",
        _DEFAULTED,
    ),
    "then-forced": ("let method; ({ method } = o); method = 'PUT'; return fetch(url, { method });", _CHANGED),
    "then-forced-and-defaulted": (
        "let method; ({ method } = o); method = 'PUT'; method = method || 'GET'; return fetch(url, { method });",
        _CHANGED,
    ),
    "then-forced-by-a-test": (
        (
            "let method; ({ method } = o); method ||= 'GET'; if (method === 'POST') method = 'PATCH'; "
            "return fetch(url, { method });"
        ),
        _CHANGED,
    ),
    "assigned-before-the-pattern": (
        "let method; method = 'PUT'; ({ method } = o); method = method || 'GET'; return fetch(url, { method });",
        _CHANGED,
    ),
    # A pattern whose source is written out gives each name its value there.
    "array": ("let init; [init] = [o]; return fetch(url, init);", _KEPT),
    "array-second": ("let u, init; [u, init] = [url, o]; return fetch(u, init);", _KEPT),
    "object-member": ("let init; ({ init } = { init: o }); return fetch(url, init);", _KEPT),
    "array-forced": (f"let init; [init] = [{_PUT}]; return fetch(url, init);", _CHANGED),
    "array-second-forced": (f"let a, init; [a, init] = [o, {_PUT}]; return fetch(url, init);", _CHANGED),
    "object-forced": (f"let init; ({{ init }} = {{ init: {_PUT} }}); return fetch(url, init);", _CHANGED),
    "object-renamed-forced": (f"let i; ({{ init: i }} = {{ init: {_PUT} }}); return fetch(url, i);", _CHANGED),
    "nested-forced": (f"let init; ({{ a: [init] }} = {{ a: [{_PUT}] }}); return fetch(url, init);", _CHANGED),
    "parameter-forced": (f"[o] = [{_PUT}]; return fetch(url, o);", _CHANGED),
    "a-new-init": ("let init; [init] = [{ method: 'PUT' }]; return fetch(url, init);", _CHANGED),
    "a-new-init-beside-another": (
        "let a, init; [a, init] = [o, { method: 'PUT' }]; return fetch(url, init);",
        _CHANGED,
    ),
}


@pytest.mark.parametrize(("body", "methods"), PATTERN_ASSIGNED.values(), ids=PATTERN_ASSIGNED)
def test_what_a_pattern_assigns_in_a_client_is_read_as_a_declaration_is(
    scan_tree: Callable[..., Scan], body: str, methods: tuple[str, str]
) -> None:
    tree = {
        "lib/api.js": f"export function api(url, o = {{}}) {{ {body} }}\n",
        "app/use.js": "import { api } from '../lib/api.js';\napi('/a');\napi('/b', { method: 'POST' });\n",
    }
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert _methods_by_path(scan) == dict(zip(("/a", "/b"), methods, strict=True))


# A `...rest` of an object the client builds from its init's members holds what that object holds, under the writes made
# on the rest: the body of `api(url, init = {})`, and the methods of four calls, `{ body }` with no method, no init,
# `GET` with a body and `PUT`.
_BUILT = "const built = { method: init.method, headers: init.headers, body: init.body }; "
_TAKE = "const { skipAuth, ...rest } = built; "
_IF_BODY = "if (rest.body && !rest.method) rest.method = 'POST'; "
_SEND_REST = "return fetch(url, rest);"
_POSTED = ("UNKNOWN", "GET", "GET", "PUT")
_AS_GIVEN = ("GET", "GET", "GET", "PUT")
_UNREAD = ("UNKNOWN", "UNKNOWN", "UNKNOWN", "UNKNOWN")
REST_OF_BUILT = {
    "a-write-under-a-test": (
        _BUILT + _TAKE + "if (!skipAuth) rest.headers = { ...rest.headers, a: '1' }; " + _IF_BODY + _SEND_REST,
        _POSTED,
    ),
    "a-write": (_BUILT + _TAKE + "rest.method = 'POST'; " + _SEND_REST, _UNREAD),
    "a-logical-assignment": (
        _BUILT + _TAKE + "rest.method ||= 'POST'; " + _SEND_REST,
        ("UNKNOWN", "UNKNOWN", "GET", "PUT"),
    ),
    "a-delete": (_BUILT + _TAKE + "delete rest.method; " + _SEND_REST, ("GET", "GET", "GET", "UNKNOWN")),
    "nothing-written": (_BUILT + _TAKE + _SEND_REST, _AS_GIVEN),
    "a-rest-of-a-rest": (
        _BUILT + "const { a, ...one } = built; const { b, ...rest } = one; " + _IF_BODY + _SEND_REST,
        _POSTED,
    ),
    "a-let-rest": (_BUILT + "let { skipAuth, ...rest } = built; " + _IF_BODY + _SEND_REST, _POSTED),
    "a-let-rest-of-the-init": ("let { skipAuth, ...rest } = init; " + _IF_BODY + _SEND_REST, _POSTED),
    "an-assigned-rest": (
        _BUILT + "let skipAuth, rest; ({ skipAuth, ...rest } = built); " + _IF_BODY + _SEND_REST,
        _POSTED,
    ),
    "members-taken-first": (
        "const { method, body } = init; const built = { method, body }; " + _TAKE + _IF_BODY + _SEND_REST,
        _POSTED,
    ),
    "members-assigned-first": (
        "let method, body; ({ method, body } = init); const built = { method, body }; " + _TAKE + _IF_BODY + _SEND_REST,
        _POSTED,
    ),
    "a-test-of-the-built-object": (
        _BUILT + _TAKE + "if (built.body && !built.method) rest.method = 'POST'; " + _SEND_REST,
        _POSTED,
    ),
    "no-rest": (_BUILT + "if (built.body && !built.method) built.method = 'POST'; return fetch(url, built);", _POSTED),
    "the-method-taken-out": (
        _BUILT + "const { method, ...rest } = built; " + _SEND_REST,
        ("GET", "GET", "GET", "UNKNOWN"),
    ),
    "a-method-of-its-own": (
        "const { a, ...rest } = { method: 'PUT', a: 1 }; " + _SEND_REST,
        ("UNKNOWN",) * 3 + ("PUT",),
    ),
    # A member that is written is not what the literal gave it.
    "the-body-written": (
        _BUILT + _TAKE + "rest.body = 'y'; " + _IF_BODY + _SEND_REST,
        ("UNKNOWN", "UNKNOWN", "GET", "PUT"),
    ),
}


@pytest.mark.parametrize(("body", "methods"), REST_OF_BUILT.values(), ids=REST_OF_BUILT)
def test_a_rest_of_a_built_object_is_read_with_its_writes(
    scan_tree: Callable[..., Scan], body: str, methods: tuple[str, str, str, str]
) -> None:
    calls = ("'/body', { body: 'x' }", "'/none'", "'/get', { method: 'GET', body: 'x' }", "'/put', { method: 'PUT' }")
    use = "import { api } from '../lib/api.js';\n" + "".join(f"api({c});\n" for c in calls)
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    tree = {"lib/api.js": f"export function api(url, init = {{}}) {{ {body} }}\n", "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert _methods_by_path(scan) == dict(zip(("/body", "/none", "/get", "/put"), methods, strict=True))


# A request with a query added to the client's URL is the client's own, so the init it is made with counts: the body of
# `api(url, init = {})`, and the methods of `api('/a')` and `api('/b', { method: 'POST' })`.
_GIVEN = ("GET", "POST")
_CHANGED = ("UNKNOWN", "UNKNOWN")
QUERY_ADDED = {
    "a-concatenation": ("return fetch(url + '?v=1', { method: 'PUT' });", _CHANGED),
    "a-template": (
        "const q = new URLSearchParams().toString(); return fetch(`${url}?${q}`, { method: 'PUT' });",
        _CHANGED,
    ),
    "a-const": ("const full = url + '?v=1'; return fetch(full, { method: 'PUT' });", _CHANGED),
    "a-fragment": ("return fetch(url + '#top', { method: 'PUT' });", _CHANGED),
    "a-choice-of-the-url-and-a-query": ("return fetch(init.q ? url + '?v=1' : url, { method: 'PUT' });", _CHANGED),
    "an-object-built-from-the-init": (
        (
            "const built = { method: init.method }; if (!built.method) built.method = 'PUT'; return fetch(url + "
            "'?v', built);"
        ),
        ("UNKNOWN", "POST"),
    ),
    "a-head-beside": ("fetch(url + '?v=1', { method: 'HEAD' }); return fetch(url, init);", _GIVEN),
    "a-variable-added-to": ("let u = url; u += '?v=1'; return fetch(u, { method: 'PUT' });", _CHANGED),
    "a-variable-added-to-under-a-test": (
        "let u = url; if (init.q) u += '?' + init.q; return fetch(u, { method: 'PUT' });",
        _CHANGED,
    ),
    "a-variable-assigned-under-a-test": (
        "let u = url; if (init.q) u = `${url}?${init.q}`; return fetch(u, { method: 'PUT' });",
        _CHANGED,
    ),
    "a-variable-added-to-itself": (
        "let u = url; if (init.q) u = u + '?v=1'; u = `${u}&w=2`; return fetch(u, { method: 'PUT' });",
        _CHANGED,
    ),
    "a-variable-added-to-by-a-closure": (
        "var u = url; const add = () => { u += '?v=1'; }; add(); return fetch(u, { method: 'PUT' });",
        _CHANGED,
    ),
    "a-variable-given-in-each-branch": (
        "let u; if (init.q) u = url + '?v=1'; else u = url; return fetch(u, { method: 'PUT' });",
        _CHANGED,
    ),
    "a-query-kept-in-a-variable": (
        "let q = ''; if (init.q) q += `?v=${init.q}`; return fetch(url + q, { method: 'PUT' });",
        _CHANGED,
    ),
    "many-queries": (
        (
            "return fetch(`${url}${init.a ? '?a' : ''}${init.b ? '&b' : ''}${init.c ? '&c' : ''}"
            "${init.d ? '&d' : ''}${init.e ? '&e' : ''}`, { method: 'PUT' });"
        ),
        _CHANGED,
    ),
    "many-queries-made-before-the-query-starts": (
        (
            "const q = `a=${init.a ? 1 : 0}&b=${init.b ? 1 : 0}&c=${init.c ? 1 : 0}&d=${init.d ? 1 : 0}"
            "&e=${init.e ? 1 : 0}`; return fetch(`${url}?${q}`, { method: 'PUT' });"
        ),
        _CHANGED,
    ),
    "many-queries-added-after-the-question-mark": (
        (
            "let u = url; u += '?' + (init.a ? 'a' : '') + (init.b ? 'b' : '') + (init.c ? 'c' : '') "
            "+ (init.d ? 'd' : '') + (init.e ? 'e' : ''); return fetch(u, { method: 'PUT' });"
        ),
        _CHANGED,
    ),
    "many-queries-joined-by-a-helper-that-adds-to-its-parameter": (
        (
            "const qs = `deep=${init.a ? 1 : 0}&b=${init.b ? 1 : 0}&c=${init.c ? 1 : 0}&d=${init.d ? 1 : 0}"
            "&e=${init.e ? 1 : 0}`; "
            "const join = (p: string, q: string) => { if (q) p = `${p}?${q}`; return p; }; "
            "return fetch(join(url, qs), { method: 'PUT' });"
        ),
        _CHANGED,
    ),
    "many-queries-assigned-after-the-question-mark": (
        (
            "const qs = `deep=${init.a ? 1 : 0}&b=${init.b ? 1 : 0}&c=${init.c ? 1 : 0}&d=${init.d ? 1 : 0}"
            "&e=${init.e ? 1 : 0}`; "
            "let u = url; u = u + '?' + qs; return fetch(u, { method: 'PUT' });"
        ),
        _CHANGED,
    ),
    "a-query-added-to-in-a-loop": (
        "let u = url + '?'; for (const k in init) u += k + '=1&'; return fetch(u, { method: 'PUT' });",
        _CHANGED,
    ),
    # Another path, or one that may be: not the client's URL.
    "a-variable-given-another-path-after-many-queries": (
        (
            "let u = url; if (init.a) u += (u.includes('?') ? '&' : '?') + 'a=' + init.a; "
            "if (init.b) u += (u.includes('?') ? '&' : '?') + 'b=' + init.b; "
            "if (init.c) u += (u.includes('?') ? '&' : '?') + 'c=' + init.c; "
            "if (init.d) u = '/log'; fetch(u, { method: 'PUT' }); return fetch(url, init);"
        ),
        _GIVEN,
    ),
    "an-empty-variable-filled": (
        "let s = ''; s ||= '/log'; fetch(url + s, { method: 'PUT' }); return fetch(url, init);",
        _GIVEN,
    ),
    "an-empty-variable-filled-under-a-test": (
        "let s = init.q ? '?q' : ''; if (!s) s = '/log'; fetch(url + s, { method: 'PUT' }); return fetch(url, init);",
        _GIVEN,
    ),
    "a-variable-written-where-a-branch-returns": (
        (
            "let t = url; const send = () => fetch(t, { method: 'PUT' }); if (init.b) { t = '/log'; return send(); } "
            "return fetch(url, init);"
        ),
        _GIVEN,
    ),
    "a-segment-added-before-the-url-is-given": (
        (
            "let u; const add = () => { u += '/log'; }; u = url; add(); fetch(u, { method: 'PUT' }); "
            "return fetch(url, init);"
        ),
        _GIVEN,
    ),
    "a-variable-given-another-path-before-many-queries": (
        (
            "let u = url; if (init.log) u = '/log'; fetch(`${u}${init.a ? '?a' : ''}${init.b ? '&b' : ''}"
            "${init.c ? '&c' : ''}${init.d ? '&d' : ''}${init.e ? '&e' : ''}`, { method: 'PUT' }); "
            "return fetch(url, init);"
        ),
        _GIVEN,
    ),
    "a-variable-declared-again-by-a-loop": (
        "var u = url; for (var u of ['/log']) {} fetch(u, { method: 'PUT' }); return fetch(url, init);",
        _GIVEN,
    ),
    "a-helper-variable-given-a-query-and-a-segment": (
        (
            "const join = (base, tail) => { let u = base; u += tail; return u; }; "
            "fetch(init.q ? join(url, '?v=1') : join(url, '/log'), { method: 'PUT' }); return fetch(url, init);"
        ),
        _GIVEN,
    ),
    "a-variable-given-another-path": (
        "let u = url; if (init.q) u = '/log'; fetch(u, { method: 'PUT' }); return fetch(url, init);",
        _GIVEN,
    ),
    "a-variable-added-another-segment": (
        "let u = url; if (init.q) u += '/log'; fetch(u, { method: 'PUT' }); return fetch(url, init);",
        _GIVEN,
    ),
    "a-segment": ("fetch(url + '/log', { method: 'PUT' }); return fetch(url, init);", _GIVEN),
    "a-suffix-nobody-reads": ("fetch(url + window.suffix, { method: 'PUT' }); return fetch(url, init);", _GIVEN),
    "a-choice-of-another-path": ("fetch(init.q ? url : '/log', { method: 'PUT' }); return fetch(url, init);", _GIVEN),
}


@pytest.mark.parametrize(("body", "methods"), QUERY_ADDED.values(), ids=QUERY_ADDED)
def test_a_request_with_an_added_query_is_the_clients_own(
    scan_tree: Callable[..., Scan], body: str, methods: tuple[str, str]
) -> None:
    use = "import { api } from '../lib/api.js';\napi('/a');\napi('/b', { method: 'POST' });\n"
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    tree = {"lib/api.js": f"export function api(url, init = {{}}) {{ {body} }}\n", "app/use.js": use}
    found = _methods_by_path(scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client))))
    assert (found["/a"], found["/b"]) == methods


# The same request made with an axios instance, which a config names a client of its own: the call is the client's, so
# it is neither a row nor an `url_not_static` diagnostic.
@pytest.mark.parametrize(
    "send",
    [
        "return axios.post(u, init);",
        "return axios.post(url + '?v=1', init);",
        "return axios.request({ ...init, url: u, method: 'PUT' });",
    ],
    ids=["a-variable", "in-place", "a-config-object"],
)
def test_an_axios_request_with_an_added_query_is_the_clients_own(scan_tree: Callable[..., Scan], send: str) -> None:
    head = "import axios from 'axios';\nexport function api(url, init = {}) {"
    wrapper = f"{head} let u = url; if (init.q) u += '?' + init.q; {send} }}\n"
    use = "import { api } from '../lib/api.js';\napi('/a');\n"
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    clients = (client, ClientSpec(kind="instance", package="axios", export="default"))
    tree = {"lib/api.js": wrapper, "app/use.js": use, "package.json": '{"dependencies":{"axios":"1"}}\n'}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=clients))
    assert _methods_by_path(scan) == {"/a": "UNKNOWN"}
    assert [p.message for p in scan.problems if p.is_diagnostic] == []


# A client that hands its request to a helper: the callers' methods where the helper sends what the client gives it,
# else unknown. Each is (the helpers, the body of `api(url, init = {})`), for `api('/a')` and
# `api('/b', { method: 'DELETE' })`.
_SENT = ("GET", "DELETE")
_PUT = "return send(url, { ...init, method: 'PUT' });"
_PASS = "return send(url, init);"
_AS_GIVEN = "function send(url, o) { return fetch(url, o); }"
_REST_RETRY = (
    "async function send(...args) { const r = await fetch(...args); return r.status === 503 ? fetch(...args) : r; }"
)
HELPER_REQUESTS = {
    "credentials-added": (
        "function send(url, o) { return fetch(url, { ...o, credentials: 'include' }); }",
        _PUT,
        _CHANGED,
    ),
    "a-retry": (
        "async function send(url, o) { const r = await fetch(url, o); return r.status === 503 ? fetch(url, o) : r; }",
        _PUT,
        _CHANGED,
    ),
    "a-token-refresh": (
        (
            "async function send(url, o) { const r = await fetch(url, o); if (r.status !== 401) return r; "
            "await fetch('/api/auth/refresh', { method: 'POST' }); return fetch(url, o); }"
        ),
        _PUT,
        _CHANGED,
    ),
    "a-url-made-a-string": ("const send = (path, o) => fetch('' + path, o);", _PUT, _CHANGED),
    "a-url-object": ("const send = (url, o) => fetch(new URL(url, location.origin), o);", _PUT, _CHANGED),
    "options-taken-apart": ("const send = (url, { timeout, ...o }) => fetch(url, o);", _PUT, _CHANGED),
    "axios-that-no-config-names": (
        "import axios from 'axios';\nconst send = (url, o) => axios(url, o);",
        _PUT,
        _CHANGED,
    ),
    "an-instance-of-axios": (
        "import axios from 'axios';\nconst http = axios.create();\nconst send = (url, o) => http.put(url, o.body);",
        _PASS,
        _CHANGED,
    ),
    "an-xml-http-request": (
        "function send(url, o) { const x = new XMLHttpRequest(); x.open('PUT', url); x.send(o.body); }",
        _PASS,
        _CHANGED,
    ),
    "the-helper-sets-the-method": ("const send = (url, o) => fetch(url, { ...o, method: 'PUT' });", _PASS, _CHANGED),
    "the-method-is-an-argument": (
        "const send = (method, url) => fetch(url, { method });",
        "return send('PUT', url);",
        _CHANGED,
    ),
    "a-method-of-an-object": (
        "const http = { send(url, o) { return fetch(url, { ...o, method: 'PUT' }); } };",
        "return http.send(url, init);",
        _CHANGED,
    ),
    "a-helper-of-a-helper": (
        "const raw = (url, o) => fetch(url, { ...o, method: 'PUT' });\nconst send = (url, o) => raw(url, o);",
        _PASS,
        _CHANGED,
    ),
    "all-arguments-passed-on": ("const send = (...args) => fetch(...args);", _PUT, _CHANGED),
    "no-init-sent": ("const send = (url, o) => fetch(url);", _PASS, ("GET", "UNKNOWN")),
    "as-given-with-a-header": (
        "function send(url, o) { return fetch(url, { ...o, headers: { a: 'b' } }); }",
        _PASS,
        _SENT,
    ),
    "as-given-twice": (
        "async function send(url, o) { const r = await fetch(url, o); return r.ok ? r : fetch(url, o); }",
        _PASS,
        _SENT,
    ),
    "as-given-through-a-url-object": (
        "const send = (url, o) => fetch(new URL(url, location.origin), o);",
        _PASS,
        _SENT,
    ),
    "as-given-all-arguments": ("const send = (...args) => fetch(...args);", _PASS, _SENT),
    "as-given-by-member": (
        "const send = (url, o) => fetch(url, { method: o.method, body: o.body });",
        _PASS,
        _SENT,
    ),
    "a-default-under-the-init": (
        "const send = (url, o) => fetch(url, { method: 'PUT', ...o });",
        _PASS,
        ("UNKNOWN", "DELETE"),
    ),
    "all-arguments-in-a-retry": (
        _REST_RETRY,
        _PUT,
        _CHANGED,
    ),
    "all-arguments-in-a-retry-as-given": (
        _REST_RETRY,
        _PASS,
        _SENT,
    ),
    "all-arguments-in-a-callback": ("const send = (...args) => retry(() => fetch(...args));", _PUT, _CHANGED),
    "all-arguments-to-a-helper-that-sets-the-method": (
        "const raw = (url, o) => fetch(url, { ...o, method: 'PUT' });\nconst send = (...args) => raw(...args);",
        _PASS,
        _CHANGED,
    ),
    "a-head-of-axios-before-a-helper": (
        (
            "import axios from 'axios';\n"
            "const send = async (url, o) => { await axios.head(url); return fetch(url, { ...o, headers: {} }); };"
        ),
        _PASS,
        _SENT,
    ),
    "an-xml-http-request-made-later": (
        "function send(url, o) { var x; x = new XMLHttpRequest(); x.open('PUT', url); x.send(o.body); }",
        _PASS,
        _CHANGED,
    ),
    "a-url-object-held-before-the-request": (
        (
            "const send = (path, o) => { const u = new URL(path, location.origin); "
            "return fetch(u, { ...o, method: 'PUT' }); };"
        ),
        _PASS,
        _CHANGED,
    ),
    "a-host-added-by-the-helper": (
        "const send = (url, o) => fetch('http://localhost:8000' + url, o);",
        _PUT,
        _CHANGED,
    ),
    "a-url-replaced-by-the-helper-as-given": (
        "const send = (url, o) => fetch(url.replace(/^x/, ''), o);",
        _PASS,
        _SENT,
    ),
    "a-head-the-helper-returns": (
        "const send = (url) => fetch(url, { method: 'HEAD' });",
        "return send(url);",
        _CHANGED,
    ),
    "an-init-inside-the-object-that-holds-the-url": (
        "const send = (req) => fetch(req.url, { ...req.init, keepalive: true });",
        "return send({ url, init: { ...init, method: 'PUT' } });",
        _CHANGED,
    ),
    "all-arguments-after-another-parameter": (
        "const send = (times, ...args) => retry(times, () => fetch(...args));",
        "return send(3, url, { ...init, method: 'PUT' });",
        _CHANGED,
    ),
    "a-config-object-held-in-a-constant": (
        "const send = (c) => fetch(c.url, { method: c.method });",
        "const config = { url, ...init, method: 'PUT' }; return send(config);",
        _CHANGED,
    ),
    "a-url-object-held-by-the-client": (
        "const send = (url, o) => fetch(url, o);\nconst log = (u, o) => fetch(u, { ...o, keepalive: true });",
        "const u = new URL(url, location.origin); return log(u, { ...init, method: 'PUT' });",
        _CHANGED,
    ),
    "a-url-constant-made-from-itself": (
        "const send = (url, o) => fetch(url, { ...o, credentials: 'include' });",
        "if (init.q) { const url = new URL(url, location.origin); return send(url, init); } return send(url, init);",
        _SENT,
    ),
    "objects-that-spread-each-other": (
        "const send = (url, o) => fetch(url, o);",
        "const a = { ...b }; const b = { ...a }; send(a); return send(url, init);",
        _SENT,
    ),
    "a-config-object": (
        "const send = (c) => fetch(c.url, { method: c.method, credentials: 'include' });",
        "return send({ url, ...init, method: 'PUT' });",
        _CHANGED,
    ),
    "a-preflight-beside": (
        "async function send(url, o) { await fetch(url, { method: 'HEAD' }); return fetch(url, o); }",
        _PASS,
        _SENT,
    ),
    "a-side-request-with-the-url-in-its-body": (
        (
            "const report = (u) => fetch('/log', { method: 'POST', body: u });\n"
            "const send = (url, o) => { report(url); return fetch(url, { ...o, headers: {} }); };"
        ),
        _PASS,
        _SENT,
    ),
    "a-request-object-handed-to-a-helper": (
        "const send = (request) => fetch(request);",
        "return send(new Request(url, init));",
        _SENT,
    ),
    "a-method-taken-apart-with-a-default": (
        "const send = (url, { method = 'GET', body }) => fetch(url, { method, body });",
        _PASS,
        _SENT,
    ),
    "all-arguments-written-over": (
        "const send = (...args) => fetch(args[0], { ...args[1], method: 'PUT' });",
        _PASS,
        _CHANGED,
    ),
    "a-helper-that-requests-another-url": (
        "const log = (u) => fetch('/log?from=' + u, { method: 'PUT' });\n" + _AS_GIVEN,
        "log(url); return send(url, init);",
        _SENT,
    ),
}


_PUTS = "const create = (url, o) => fetch(url, { ...o, method: 'POST' });\n"
_AXIOS = "import axios from 'axios';\n"
# Forms in which the client sends another method than its caller's, and their nearest controls.
METHOD_SENDS = {
    "a-fallback-through-another-helper": (
        _PUTS + "async function send(url, o) { const r = await fetch(url, o); "
        "if (r.status === 405) return create(url, o); return r; }",
        _PASS,
        _CHANGED,
    ),
    "a-request-through-another-helper-before-the-returned-one": (
        _PUTS + "async function send(url, o) { await create(url, o); return fetch(url, o); }",
        _PASS,
        _CHANGED,
    ),
    "a-fallback-that-passes-the-init-on": (
        (
            "const again = (url, o) => fetch(url, o);\n"
            "async function send(url, o) { const r = await fetch(url, o); "
            "if (r.status === 503) return again(url, o); return r; }"
        ),
        _PASS,
        _SENT,
    ),
    "an-axios-instance-held-by-a-let": (
        _AXIOS + "let http = axios.create();",
        "return http.put(url, init.body);",
        _CHANGED,
    ),
    "an-axios-instance-held-by-a-class-field": (
        _AXIOS + "class Http { http = axios.create(); put(url, b) { return this.http.put(url, b); } }\n"
        "const c = new Http();",
        "return c.put(url, init.body);",
        _CHANGED,
    ),
    "an-axios-instance-returned-by-a-function": (
        _AXIOS + "function make() { return axios.create(); }",
        "return make().put(url, init.body);",
        _CHANGED,
    ),
    "a-path-before-the-url-handed-to-a-helper": (
        "function send(url, o) { return fetch(url, { ...o, keepalive: true }); }",
        "return send(`/v2${url}`, { ...init, method: 'PUT' });",
        _CHANGED,
    ),
    "a-config-object-a-function-builds": (
        (
            "const send = ({ url, ...rest }) => fetch(url, rest);\n"
            "const build = (url, i) => ({ url, ...i, method: 'PUT' });"
        ),
        "return send(build(url, init));",
        _CHANGED,
    ),
    "a-function-of-a-package-handed-both": (
        "import { authFetch } from 'auth-lib';",
        "return authFetch(url, init);",
        _SENT,
    ),
    "a-wrapped-fetch-handed-both": (
        "import { withAuth } from 'auth-lib';\nconst send = withAuth(fetch);",
        "return send(url, { ...init, credentials: 'include' });",
        _SENT,
    ),
    "a-member-of-an-injected-object-handed-both": ("", "return window.http.fetch(url, init);", _SENT),
    "a-beacon": ("", "navigator.sendBeacon(url);", _CHANGED),
    "an-object-written-for-a-package": (
        "import sdk from 'sdk';",
        "return sdk.request(url, { method: 'PUT' });",
        _CHANGED,
    ),
    "a-body-alone-handed-to-a-package": ("import sdk from 'sdk';", "return sdk.put(url, init.body);", _CHANGED),
}


@pytest.mark.parametrize(
    ("helpers", "body", "methods"),
    [*HELPER_REQUESTS.values(), *METHOD_SENDS.values()],
    ids=[*HELPER_REQUESTS, *METHOD_SENDS],
)
def test_a_request_a_client_makes_through_a_helper_is_the_clients_own(
    scan_tree: Callable[..., Scan], helpers: str, body: str, methods: tuple[str, str]
) -> None:
    use = "import { api } from '../lib/api.js';\napi('/a');\napi('/b', { method: 'DELETE' });\n"
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    wrapper = f"{helpers}\nexport function api(url, init = {{}}) {{ {body} }}\n"
    tree = {"lib/api.js": wrapper, "app/use.js": use, "package.json": '{"dependencies":{"axios":"1"}}\n'}
    found = _methods_by_path(scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client))))
    assert (found["/a"], found["/b"]) == methods


def test_an_init_handed_to_a_helper_inside_an_object_is_not_said_to_be_dropped(
    scan_tree: Callable[..., Scan],
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    wrapper = "const send = (url, { init }) => fetch(url, init);\nexport function api(url, init) { return send(url, { init }); }\n"
    use = "import { api } from '../lib/api.js';\napi('/a');\napi('/b', { method: 'DELETE' });\n"
    tree = {"lib/api.js": wrapper, "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.js"] == ["UNKNOWN", "UNKNOWN"]
    said = [p.message for p in scan.problems if p.message.startswith("api call:")]
    assert len(said) == 2
    assert not [message for message in said if "does not pass" in message], said


# What a client with no parameter for an init sends, by `default_method`, and the method its callers are listed with.
NO_INIT_PARAMETER = {
    "a-method-of-its-own": ("return fetch(url, { method: 'PUT' });", "GET", "UNKNOWN"),
    "the-configured-method": ("return fetch(url, { method: 'PUT' });", "PUT", "PUT"),
    "no-init": ("return fetch(url);", "GET", "GET"),
    "a-helper-that-sets-one": ("return put(url);", "GET", "UNKNOWN"),
    "a-request-not-found": ("return window.sdk.send(url, window.body);", "GET", "UNKNOWN"),
    "a-request-not-found-with-a-configured-method": ("return window.sdk.send(url, window.body);", "PUT", "PUT"),
}


@pytest.mark.parametrize(("body", "default", "method"), NO_INIT_PARAMETER.values(), ids=NO_INIT_PARAMETER)
def test_a_client_with_no_init_parameter_is_listed_with_what_it_sends(
    scan_tree: Callable[..., Scan], body: str, default: str, method: str
) -> None:
    client = ClientSpec(
        kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1, default_method=default
    )
    wrapper = f"const put = (u) => fetch(u, {{ method: 'PUT' }});\nexport function api(url) {{ {body} }}\n"
    tree = {"lib/api.js": wrapper, "app/use.js": "import { api } from '../lib/api.js';\napi('/a');\n"}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.js"] == [method], scan.problems


def test_a_namesake_with_no_init_parameter_is_no_part_of_a_client(scan_tree: Callable[..., Scan]) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    tree = {
        "lib/api.js": "function api(url, init = {}) { return fetch(url, { ...init }); }\napi('/a', { method: 'POST' });\n",
        "lib/other.js": "function api(url) { return fetch(url, { cache: 'no-store' }); }\n",
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/lib/api.js"] == ["POST"], scan.problems


# Wrappers as people write them, each a module that exports its client. A string is the body of `api(url, init = {})`,
# a `call` client; `(head, body)` puts `head` before it.
_CONFIG_BUILT = "const config = { method: init.method || 'GET', body: init.body, headers: { a: 't' } };"
_REFRESHED = (
    "let res = await fetch(url, config); "
    "if (res.status === 401) res = await fetch(url, { ...config, headers: { a: 't2' } }); return res;"
)
_BUILD_INIT = "function buildInit(o) { return { method: o.method ?? 'GET', body: o.body, headers: { a: 't' } }; }\n"
_CONFIG_FOR_AXIOS = "const config = { method: init.method || 'get', data: init.body }; "
_SEND_CONFIG = " return fetch(url, { ...config });"
_CONFIG_TAKEN = "const config = { method: init.method, body: init.body }; "
CALL_WRAPPERS = {
    "pass-through": "return fetch(url, init);",
    "json-headers": "return fetch(url, { ...init, headers: { 'Content-Type': 'application/json', ...init.headers } });",
    "auth-headers-object": (
        "const headers = new Headers(init.headers); headers.set('Authorization', window.token); "
        "return fetch(url, { ...init, headers });"
    ),
    "auth-header-written": "init.headers = { ...init.headers, Authorization: window.token }; return fetch(url, init);",
    "timeout-controller": (
        "const c = new AbortController(); const t = setTimeout(() => c.abort(), 5000); "
        "try { return await fetch(url, { ...init, signal: c.signal }); } finally { clearTimeout(t); }"
    ),
    "timeout-taken-out": (
        "const { timeout = 5000, ...rest } = init; const c = new AbortController(); "
        "setTimeout(() => c.abort(), timeout); return fetch(url, { ...rest, signal: c.signal });"
    ),
    "retry-loop": (
        "for (let i = 0; i < 3; i++) { const res = await fetch(url, init); if (res.ok) return res; } "
        "return fetch(url, init);"
    ),
    "refresh-after-401": _CONFIG_BUILT + " " + _REFRESHED,
    "refresh-after-401-of-a-copy": "const config = { ...init, headers: { ...init.headers } }; " + _REFRESHED,
    "build-init-helper": (_BUILD_INIT, "const config = buildInit(init); return fetch(url, config);"),
    "build-init-helper-held-and-spread": (
        _BUILD_INIT,
        "const config = buildInit(init); return fetch(url, { ...config, credentials: 'include' });",
    ),
    "build-init-helper-spread": (_BUILD_INIT, "return fetch(url, { ...buildInit(init), credentials: 'include' });"),
    "defaults-merged": (
        "const DEFAULTS = { headers: { a: 'b' } };\n",
        (
            "const config = { ...DEFAULTS, ...init, headers: { ...DEFAULTS.headers, ...init.headers } }; "
            "return fetch(url, config);"
        ),
    ),
    "defaults-merged-then-spread": (
        "const config = { method: 'GET', ...init }; return fetch(url, { ...config, credentials: 'include' });"
    ),
    "object-assign-merged": "const config = Object.assign({ method: 'GET' }, init); return fetch(url, config);",
    "object-assign-onto-built": (
        "const base = { method: init.method || 'GET' }; "
        "return fetch(url, Object.assign({}, base, { body: init.body }));"
    ),
    "object-assign-onto-built-held": (
        "const base = { method: init.method || 'GET' }; "
        "const config = Object.assign({}, base, { body: init.body }); return fetch(url, config);"
    ),
    "body-stringified": (
        "const config = { method: init.method || 'GET' }; if (init.body) config.body = JSON.stringify(init.body); "
        "return fetch(url, config);"
    ),
    "body-stringified-then-spread": (
        "const config = { method: init.method || 'GET' }; if (init.body) config.body = JSON.stringify(init.body); "
        "return fetch(url, { ...config, credentials: 'include' });"
    ),
    "form-data-check": (
        "const config = { method: init.method || 'GET', body: init.body, headers: {} }; "
        "if (!(init.body instanceof FormData)) config.headers['Content-Type'] = 'application/json';" + _SEND_CONFIG
    ),
    "query-parameters-taken-out": (
        "const { params, ...rest } = init; const query = params ? '?' + new URLSearchParams(params) : ''; "
        "return fetch(`${url}${query}`, rest);"
    ),
    "query-parameters-added": (
        "if (init.params) url += '?' + new URLSearchParams(init.params); return fetch(url, { ...init });"
    ),
    "response-parsed": (
        "const config = { method: init.method, body: init.body }; const res = await fetch(url, { ...config }); "
        "if (!res.ok) throw new Error(res.statusText); return res.json();"
    ),
    "errors-reported": (
        _CONFIG_BUILT + " try { return await fetch(url, { ...config }); } "
        "catch (error) { console.error(error); throw error; }"
    ),
    "credentials-beside-built": _CONFIG_TAKEN + "return fetch(url, { ...config, credentials: 'include' });",
    "new-request": "const request = new Request(url, init); return fetch(request);",
    "new-request-of-built": _CONFIG_BUILT + " return fetch(new Request(url, { ...config }));",
    "rest-of-built": (
        "const config = { method: init.method || 'GET', body: init.body, timeout: 1 }; "
        "const { timeout, ...rest } = config; return fetch(url, { ...rest, signal: AbortSignal.timeout(timeout) });"
    ),
    "members-added-when-given": (
        "const config = {}; if (init.method) config.method = init.method; if (init.body) config.body = init.body;"
        + _SEND_CONFIG
    ),
    # Each link spreads the one before it twice: what a spread gives must not double with it.
    "spread-twice-40-links": (
        "const a0 = { method: init.method };"
        + "".join(f" const a{i} = {{ ...a{i - 1}, ...a{i - 1} }};" for i in range(1, 40))
        + " return fetch(url, { ...a39 });"
    ),
    "axios-of-built": ("import axios from 'axios';\n", _CONFIG_FOR_AXIOS + "return axios({ url, ...config });"),
    "axios-request-of-built": (
        "import axios from 'axios';\n",
        _CONFIG_FOR_AXIOS + "return axios.request({ url, ...config });",
    ),
    "ky-of-built": ("import ky from 'ky';\n", _CONFIG_FOR_AXIOS + "return ky(url, { ...config });"),
}
# The other kinds of client: (kind, module).
OTHER_WRAPPERS = {
    "options-object": (
        "options",
        (
            "export function api({ url, ...options }) { "
            "const config = { method: options.method || 'GET', body: options.body }; return fetch(url, { "
            "...config }); }"
        ),
    ),
    "options-object-destructured": (
        "options",
        (
            "export function api({ url, method = 'GET', body }) { const config = { method, body }; "
            "return fetch(url, { ...config, headers: { a: 't' } }); }"
        ),
    ),
    "class-request": (
        "method",
        (
            "export class Api { headers = { a: 't' }; async request(url, init = {}) { "
            "const config = { method: init.method || 'GET', headers: this.headers }; "
            "return fetch(url, { ...config }); } }\nexport const client = new Api();"
        ),
    ),
    "class-request-with-refresh": (
        "method",
        "export class Api { async request(url, init = {}) { " + _CONFIG_BUILT + " " + _REFRESHED + " } }\n"
        "export const client = new Api();",
    ),
    "instance-request": (
        "instance",
        (
            "export const http = { request({ url, ...o }) { const config = { method: o.method || 'GET', body: "
            "o.body }; "
            "return fetch(url, { ...config }); } };"
        ),
    ),
}
# Clients that change what a caller passes through a spread: (body, methods of the three calls).
_PUT_EXTRA = "return fetch(url, { ...init, ...extra });"
_ALL_UNREAD = ("UNKNOWN", "UNKNOWN", "UNKNOWN")
_PUT_STAYS = ("UNKNOWN", "UNKNOWN", "PUT")
_GET_STAYS = ("GET", "UNKNOWN", "UNKNOWN")
SPREAD_CHANGES = {
    "forced-literal": ("const config = { method: 'PUT' }; return fetch(url, { ...init, ...config });", _PUT_STAYS),
    "default-before": (
        "const config = { method: 'PUT' }; return fetch(url, { ...config, ...init });",
        ("UNKNOWN", "POST", "PUT"),
    ),
    "written": (_CONFIG_TAKEN + "config.method = 'PUT';" + _SEND_CONFIG, _PUT_STAYS),
    "written-under-unread": (_CONFIG_TAKEN + "if (window.flag) config.method = 'PUT';" + _SEND_CONFIG, _PUT_STAYS),
    "written-by-helper": (
        _CONFIG_TAKEN + "tweak(config); return fetch(url, { ...config }); function tweak(o) { o.method = 'PUT'; }",
        _PUT_STAYS,
    ),
    "written-by-alias": (_CONFIG_TAKEN + "const other = config; other.method = 'PUT';" + _SEND_CONFIG, _PUT_STAYS),
    "written-after-the-spread": (
        "const extra = {}; const res = fetch(url, { ...init, ...extra }); extra.method = 'PUT'; return res;",
        _PUT_STAYS,
    ),
    "choice-of-put-or-nothing": (
        "const extra = window.flag ? { method: 'PUT' } : {}; " + _PUT_EXTRA,
        _PUT_STAYS,
    ),
    "assigned-under-unread": ("let extra; if (window.flag) extra = { method: 'PUT' }; " + _PUT_EXTRA, _PUT_STAYS),
    "added-under-unread": ("const extra = {}; if (window.flag) extra.method = 'PUT'; " + _PUT_EXTRA, _PUT_STAYS),
    "spread-of-a-spread": ("const a = { method: 'PUT' }; const extra = { ...a }; " + _PUT_EXTRA, _PUT_STAYS),
    "of-a-rest": (
        _CONFIG_TAKEN + "const { a, ...rest } = config; rest.method = 'PUT'; return fetch(url, { ...rest });",
        _PUT_STAYS,
    ),
    "caller-or-nothing": (
        "const extra = window.flag ? { method: init.method } : {}; return fetch(url, { ...extra });",
        _GET_STAYS,
    ),
    "no-method-passed": ("const config = { body: init.body };" + _SEND_CONFIG, _GET_STAYS),
    "deleted": (_CONFIG_TAKEN + "delete config.method;" + _SEND_CONFIG, _GET_STAYS),
    "rest-takes-it": (
        _CONFIG_TAKEN + "const { method, ...rest } = config; return fetch(url, { ...rest });",
        _GET_STAYS,
    ),
    "a-new-copy-of-itself": (
        "let config = { method: init.method }; config = { ...config, a: 1 };" + _SEND_CONFIG,
        _ALL_UNREAD,
    ),
    "copies-of-each-other": (
        "let one = { method: init.method }; let two = { ...one }; one = { ...two }; return fetch(url, { ...one });",
        _ALL_UNREAD,
    ),
    "a-getter": ("const extra = { get method() { return 'PUT'; } }; " + _PUT_EXTRA, _ALL_UNREAD),
}

_WRAPPER_CALLS = {
    "call": ("api", "api('/a'); api('/b', { method: 'POST', body: 'x' }); api('/c', { method: 'PUT', body: 'x' });"),
    "method": (
        "client",
        (
            "client.request('/a'); client.request('/b', { method: 'POST', body: 'x' }); "
            "client.request('/c', { method: 'PUT', body: 'x' });"
        ),
    ),
    "options": (
        "api",
        (
            "api({ url: '/a' }); api({ url: '/b', method: 'POST', body: 'x' }); "
            "api({ url: '/c', method: 'PUT', body: 'x' });"
        ),
    ),
    "instance": (
        "http",
        (
            "http.request({ url: '/a' }); http.request({ url: '/b', method: 'POST', data: 'x' }); "
            "http.request({ url: '/c', method: 'PUT', data: 'x' });"
        ),
    ),
}
_WRAPPER_CLIENTS = {
    "call": ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1),
    "method": ClientSpec(
        kind="method", module="frontend/lib/api.js", export="Api", member="request", url_arg=0, init_arg=1
    ),
    "options": ClientSpec(
        kind="options",
        module="frontend/lib/api.js",
        export="api",
        options_arg=0,
        url_property="url",
        method_property="method",
    ),
    "instance": ClientSpec(kind="instance", module="frontend/lib/api.js", export="http"),
}


def _wrapper_methods(
    scan_tree: Callable[..., Scan], kind: str, module: str, fetch: bool = True, files: dict[str, str] | tuple[()] = ()
) -> tuple[str, ...]:
    # ``combinations`` imports this module.
    from combinations import LIBRARY

    export, calls = _WRAPPER_CALLS[kind]
    client = _WRAPPER_CLIENTS[kind]
    libraries = tuple(ClientSpec(kind="instance", package=name, export="default") for name in ("axios", "ky"))
    tree = {
        **LIBRARY,
        **dict(files),
        "lib/api.js": module + "\n",
        "app/use.js": f"import {{ {export} }} from '../lib/api.js';\n{calls}\n",
    }
    found = _methods_by_path(
        scan_tree(tree, replace(JS_FRONTEND, clients=(*((FETCH_SPEC,) if fetch else ()), *libraries, client)))
    )
    return tuple(found[path] for path in ("/a", "/b", "/c"))


def _wrapper_module(written: str | tuple[str, str]) -> str:
    head, body = written if isinstance(written, tuple) else ("", written)
    return f"{head}export async function api(url, init = {{}}) {{ {body} }}"


@pytest.mark.parametrize("name", [*CALL_WRAPPERS, *OTHER_WRAPPERS])
def test_a_wrapper_as_people_write_it_keeps_its_callers_method(scan_tree: Callable[..., Scan], name: str) -> None:
    kind, module = OTHER_WRAPPERS.get(name) or ("call", _wrapper_module(CALL_WRAPPERS[name]))
    assert _wrapper_methods(scan_tree, kind, module) == ("GET", "POST", "PUT")


@pytest.mark.parametrize(("body", "methods"), SPREAD_CHANGES.values(), ids=SPREAD_CHANGES)
def test_a_spread_that_changes_the_method_is_not_the_callers(
    scan_tree: Callable[..., Scan], body: str, methods: tuple[str, str, str]
) -> None:
    assert _wrapper_methods(scan_tree, "call", _wrapper_module(body)) == methods


# A helper that returns `fetch(url, init)` with its own first two parameters as they are is that request: what the
# client does to the init it hands over counts, whether or not `fetch` is configured. (head, body, methods.)
_SEND_ON = "const send = (url, options) => fetch(url, options);\n"
_AS_CALLED = ("GET", "POST", "PUT")
_RETRIED = (
    "async function send(u, o) { const r = await fetch(u, o); if (r.status === 401) return again(u, o); return r; }\n"
    "const again = (u, o) => send(u, o);\n"
)
HELPER_SENDS = {
    "a-method-of-its-own": (_SEND_ON, "return send(url, { ...init, method: 'PUT' });", _PUT_STAYS),
    "a-write-on-a-copy": (
        _SEND_ON,
        "const copy = { ...init }; if (!copy.method) copy.method = 'PUT'; return send(url, copy);",
        ("UNKNOWN", "POST", "PUT"),
    ),
    "a-function-declaration": (
        "async function send(url, options) { return await fetch(url, options); }\n",
        "return send(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    "a-helper-of-a-helper": (
        _SEND_ON + "const outer = (u, o) => send(u, o);\n",
        "return outer(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    "an-imported-helper": ("import { send } from './send.js';\n", "return send(url, { method: 'PUT' });", _PUT_STAYS),
    "a-helper-inside-the-client": (
        "",
        "const go = (u, o) => fetch(u, o); return go(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    "the-init-as-it-is": (_SEND_ON, "return send(url, init);", _AS_CALLED),
    "a-write-before-arguments-are-passed-on": (
        _SEND_ON,
        "init.method = 'PUT'; return send(...arguments);",
        _PUT_STAYS,
    ),
    "no-init-passed": (_SEND_ON, "return send(url);", ("GET", "UNKNOWN", "UNKNOWN")),
    "a-side-request": (_SEND_ON, "send('/log', { method: 'POST' }); return fetch(url, init);", _AS_CALLED),
    # The only request of a helper, made on every run of it.
    "awaited-and-checked": (
        (
            "async function send(url, options) { const r = await fetch(url, options); if (!r.ok) throw new Error(); "
            "return r.json(); }\n"
        ),
        "return send(url, { ...init, method: 'PUT' });",
        _PUT_STAYS,
    ),
    "chained-on": (
        "const send = (url, options) => fetch(url, options).then((r) => r.json());\n",
        "return send(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    "awaited-and-not-returned": (
        "async function send(url, options) { await fetch(url, options); }\n",
        "return send(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    "beside-a-refresh-and-a-log": (
        (
            "const refresh = () => fetch('/auth', { method: 'POST' }); const log = (url) => console.log(url);\n"
            "async function send(url, options) { log(url); await refresh(); const r = await fetch(url, options); "
            "return r; }\n"
        ),
        "return send(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    "after-a-guard-and-in-a-try": (
        (
            "async function send(url, options) { if (!url) throw new Error(); try { const r = await "
            "fetch(url, options); "
            "return r; } catch (error) { console.log(error); throw error; } }\n"
        ),
        "return send(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    "that-calls-itself-again": (
        (
            "async function send(url, options) { const r = await fetch(url, options); "
            "if (r.status === 429) return send(url, options); return r; }\n"
        ),
        "return send(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    # Two that call each other, as a retry through a second one, in either order of asking.
    "asked-after-the-one-that-calls-it-back": (
        _RETRIED,
        "await again(url, init); return send(url, { ...init, method: 'PUT' });",
        _PUT_STAYS,
    ),
    "asked-before-the-one-that-calls-it-back": (
        _RETRIED,
        "await send(url, init); return again(url, { ...init, method: 'PUT' });",
        _PUT_STAYS,
    ),
    # Three that all call each other, one passing on by the call it returns, which leaves its others unread.
    "asked-after-one-whose-circle-was-not-read": (
        (
            "async function first(u, o) { await fetch(u, o); await second(u, o); await first(u, o); return "
            "third(u, o); }\n"
            "async function second(u, o) { await second(u, o); await fetch(u, o); await first(u, o); }\n"
            "async function third(u, o) { await first(u, o); await fetch(u, o); }\n"
        ),
        "await first(url, init); await second(url, init); return third(url, { ...init, method: 'PUT' });",
        _PUT_STAYS,
    ),
    "a-helper-of-an-awaiting-helper": (
        (
            "async function send(url, options) { const r = await fetch(url, options); return r; }\n"
            "async function outer(u, o) { const r = await send(u, o); return r.json(); }\n"
        ),
        "return outer(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    "an-awaiting-helper-the-init-as-it-is": (
        "async function send(url, options) { const r = await fetch(url, options); return r.json(); }\n",
        "const r = await send(url, init); if (r.expired) return send(url, init); return r;",
        _AS_CALLED,
    ),
    "two-requests": (
        (
            "async function send(url, options) { await fetch('/log', { method: 'POST' }); const r = await "
            "fetch(url, options); "
            "return r; }\n"
        ),
        "return send(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    "a-request-under-a-condition": (
        "async function send(url, options) { if (options.method) { await fetch(url, options); } }\n",
        "return send(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    "a-request-in-a-callback": (
        "const send = (url, options) => retry(() => fetch(url, options));\n",
        "return send(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    "an-awaiting-helper-that-assigns-its-options": (
        (
            "async function send(url, options) { options = options || {}; const r = await fetch(url, options); "
            "return r; }\n"
        ),
        "return send(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
    "a-helper-that-calls-itself": (
        "const send = (url, options) => send(url, options);\n",
        "return send(url, { method: 'PUT' });",
        ("UNKNOWN", "UNKNOWN", "UNKNOWN"),
    ),
    "another-order": (
        "const swapped = (options, url) => fetch(url, options);\n",
        "return swapped({ method: 'PUT' }, url);",
        _PUT_STAYS,
    ),
    "a-helper-that-adds-to-the-init": (
        "const send = (url, options) => fetch(url, { ...options, keepalive: true });\n",
        "return send(url, { method: 'PUT' });",
        _PUT_STAYS,
    ),
}


@pytest.mark.parametrize("fetch", [True, False], ids=["fetch-configured", "client-only"])
@pytest.mark.parametrize(("head", "body", "methods"), HELPER_SENDS.values(), ids=HELPER_SENDS)
def test_a_helper_that_passes_a_request_on_is_that_request(
    scan_tree: Callable[..., Scan], head: str, body: str, methods: tuple[str, str, str], fetch: bool
) -> None:
    files = {"lib/send.js": "export " + _SEND_ON}
    assert _wrapper_methods(scan_tree, "call", _wrapper_module((head, body)), fetch, files) == methods


@pytest.mark.scaling
def test_each_helper_that_passes_a_request_on_is_read_once(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    frontend = replace(JS_FRONTEND, clients=(FETCH_SPEC, client))

    def written(name: str, inner: str) -> Path:
        helpers = "const h0 = (u, o) => fetch(u, o);\n" + "".join(
            f"const h{i} = (u, o) => {inner.format(i - 1)}(u, o);\n" for i in range(1, 800)
        )
        body = "".join(f"h{i}(url, init); " for i in range(800))
        write_tree(tmp_path / name, {"lib/api.js": _wrapper_module((helpers, body)) + "\n"})
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, frontend, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert not [p for p in result.problems if p.kind == "analysis_failed"]

    # Each helper passes on to the one before, which the client calls too, against each sending the request itself.
    assert_child_costs_like(written("hard", "h{}"), written("easy", "fetch"), scan, max_ratio=2.5)


@pytest.mark.scaling
def test_a_file_of_hand_ons_of_an_instance_member_is_read_once(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    frontend = replace(JS_FRONTEND, clients=(FETCH_SPEC,))

    def written(name: str, hand_on: str) -> Path:
        body = (
            "class Store { constructor() { this.options = {}; } }\nconst store = new Store();\n"
            + "".join(hand_on.format(i) for i in range(2500))
            + "fetch('/y', { ...store.options });\n"
        )
        write_tree(tmp_path / name, {"use.js": body})
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, frontend, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert [c["method"] for c in result.calls] == ["GET"], result.calls

    # Each variable that takes the member is judged by its own scope: the whole file, or a function of its own.
    hard = written("hard", "const v{0} = store.options;\n")
    assert_child_costs_like(
        hard, written("easy", "function f{0}() {{ const v = store.options; }}\n"), scan, max_ratio=2.5
    )


@pytest.mark.scaling
def test_the_writes_under_a_method_name_are_read_once(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    frontend = replace(JS_FRONTEND, clients=(FETCH_SPEC,))

    def written(name: str, member: str) -> Path:
        body = "".join(
            f"export class C{i} {{ get() {{ return {{}}; }} go() {{ return fetch('/a', {{ ...this.get() }}); }} }}\n"
            f"export function w{i}(x, v) {{ x.{member} = v; }}\n"
            for i in range(1500)
        )
        write_tree(tmp_path / name, {"use.js": body})
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, frontend, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert len(result.calls) == 1500, result.problems[:3]

    # Every write may be on an object of any of the classes, against writes under a name no class has.
    assert_child_costs_like(written("hard", "get"), written("easy", "other"), scan, max_ratio=2.5)


@pytest.mark.scaling
def test_the_classes_a_mixin_is_handed_are_found_in_one_pass(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    frontend = replace(JS_FRONTEND, clients=(FETCH_SPEC,))

    def written(name: str, member: str) -> Path:
        body = f"export const mix = (B) => class extends B {{ {member}() {{ return {{}}; }} }};\n" + "".join(
            f"export class C{i} {{ get() {{ return {{}}; }} go() {{ return fetch('/a', {{ ...this.get() }}); }} }}\n"
            f"export const m{i} = mix(C{i});\n"
            for i in range(1500)
        )
        write_tree(tmp_path / name, {"use.js": body})
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, frontend, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert len(result.calls) == 1500, result.problems[:3]

    # The mixin declares the method the classes call, against one they do not.
    assert_child_costs_like(written("hard", "get"), written("easy", "other"), scan, max_ratio=2.5)


# A helper's own default init, as a default of the client's own: (module, methods for a GET, a POST and a PUT caller).
_DEFAULTING = "const send = (url, options = { method: 'PUT' }) => fetch(url, options);\n"
_AWAITING_DEFAULT = (
    "async function send(url, options = { method: 'PUT' }) { const r = await fetch(url, options); return r; }\n"
)
_HANDS_ON = "export const api = (url, init) => send(url, init);"
_SENDS_NONE = "export const api = (url, init) => send(url);"
HELPER_DEFAULTS = {
    "none-given": (_DEFAULTING + _SENDS_NONE, _PUT_STAYS),
    "the-init-handed-on": (_DEFAULTING + _HANDS_ON, ("UNKNOWN", "POST", "PUT")),
    "undefined-given": (_DEFAULTING + "export const api = (url, init) => send(url, undefined);", _PUT_STAYS),
    "the-init-or-undefined": (
        _DEFAULTING + "export const api = (url, init) => send(url, init || undefined);",
        ("UNKNOWN", "POST", "PUT"),
    ),
    "arguments-passed-on": (
        _DEFAULTING + "export function api(url, init) { return send(...arguments); }",
        ("UNKNOWN", "POST", "PUT"),
    ),
    "an-awaiting-helper": (_AWAITING_DEFAULT + _SENDS_NONE, _PUT_STAYS),
    "through-another-helper": (
        _DEFAULTING + "const outer = (u, o) => send(u, o);\nexport const api = (url, init) => outer(url);",
        _PUT_STAYS,
    ),
    "the-outer-default-first": (
        _DEFAULTING + "const outer = (u, o = {}) => send(u, o);\nexport const api = (url, init) => outer(url);",
        ("GET", "UNKNOWN", "UNKNOWN"),
    ),
    "behind-the-clients-own": (_DEFAULTING + "export const api = (url, init = {}) => send(url, init);", _AS_CALLED),
    "an-init-of-the-clients": (
        _DEFAULTING + "export const api = (url, init) => send(url, { headers: {} });",
        ("GET", "UNKNOWN", "UNKNOWN"),
    ),
    "without-a-method-handed-on": ("const send = (u, o = {}) => fetch(u, o);\n" + _HANDS_ON, _AS_CALLED),
    "without-a-method-none-given": (
        "const send = (u, o = {}) => fetch(u, o);\n" + _SENDS_NONE,
        ("GET", "UNKNOWN", "UNKNOWN"),
    ),
}


@pytest.mark.parametrize("fetch", [True, False], ids=["fetch-configured", "client-only"])
@pytest.mark.parametrize(("module", "methods"), HELPER_DEFAULTS.values(), ids=HELPER_DEFAULTS)
def test_a_helpers_default_init_counts_as_the_clients_would(
    scan_tree: Callable[..., Scan], module: str, methods: tuple[str, str, str], fetch: bool
) -> None:
    assert _wrapper_methods(scan_tree, "call", module, fetch) == methods


# Defaults that are not written out in place: (what the module declares, the default).
_DEFAULTS_WITH_A_METHOD = {
    "a-constant": ("const DEFAULTS = { method: 'PUT' };", "DEFAULTS"),
    "a-spread-of-one": ("const DEFAULTS = { method: 'PUT' };", "{ ...DEFAULTS }"),
    "a-call": ("const make = () => ({ method: 'PUT' });", "make()"),
    "a-member": ("const settings = { init: { method: 'PUT' } };", "settings.init"),
    "a-choice": ("const flag = window.flag;", "flag ? { method: 'PUT' } : {}"),
    "an-imported-one": ("import { PUTS } from './defaults.js';", "PUTS"),
}
_DEFAULTS_WITHOUT_ONE = {
    "a-constant": ("const DEFAULTS = { credentials: 'include' };", "DEFAULTS"),
    "a-spread-of-one": ("const DEFAULTS = { headers: {} };", "{ ...DEFAULTS, cache: 'no-store' }"),
    "a-call": ("const make = () => ({ headers: {} });", "make()"),
    "an-imported-one": ("import { PLAIN } from './defaults.js';", "PLAIN"),
    "a-namespace-member": ("import * as settings from './defaults.js';", "settings.PLAIN"),
    "a-choice": ("const flag = window.flag;", "flag ? { credentials: 'include' } : {}"),
}
_DEFAULT_PLACES = {
    "of-the-client": "{head}\nexport const api = (url, init = {default}) => fetch(url, init);",
    "of-a-helper": (
        "{head}\nconst send = (u, o = {default}) => fetch(u, o);\nexport const api = (url, init) => send(url, init);"
    ),
}
_DEFAULT_FILES = {
    "lib/defaults.js": "export const PUTS = { method: 'PUT' }; export const PLAIN = { credentials: 'include' };"
}


@pytest.mark.parametrize("place", _DEFAULT_PLACES)
@pytest.mark.parametrize(
    ("written", "methods"),
    [(written, ("UNKNOWN", "POST", "PUT")) for written in _DEFAULTS_WITH_A_METHOD.values()]
    + [(written, _AS_CALLED) for written in _DEFAULTS_WITHOUT_ONE.values()],
    ids=[f"with-{name}" for name in _DEFAULTS_WITH_A_METHOD] + [f"without-{name}" for name in _DEFAULTS_WITHOUT_ONE],
)
def test_a_default_kept_elsewhere_is_read_as_a_spread_of_it(
    scan_tree: Callable[..., Scan], place: str, written: tuple[str, str], methods: tuple[str, str, str]
) -> None:
    head, default = written
    module = _DEFAULT_PLACES[place].replace("{head}", head).replace("{default}", default)
    assert _wrapper_methods(scan_tree, "call", module, files=_DEFAULT_FILES) == methods


# A client's own writes on its init, over a default without a method: (the writes, methods of /a, /b and /c).
_WRITES_OVER_A_DEFAULT = {
    "a-header": ("init.headers = { a: 1 };", _AS_CALLED),
    "a-method-filled": ("init.method ||= 'GET';", _AS_CALLED),
    "a-method-recased": ("if (init.method) init.method = init.method.toUpperCase();", _AS_CALLED),
    "a-method-for-a-body": ("if (init.body) init.method = 'POST';", ("GET", "POST", "UNKNOWN")),
    "a-method-of-its-own": ("init.method = 'PUT';", _PUT_STAYS),
}


@pytest.mark.parametrize(("writes", "methods"), _WRITES_OVER_A_DEFAULT.values(), ids=_WRITES_OVER_A_DEFAULT)
@pytest.mark.parametrize("default", ["DEFAULTS", "{}"], ids=["a-constant", "a-literal"])
def test_a_default_is_read_beside_the_clients_own_writes(
    scan_tree: Callable[..., Scan], default: str, writes: str, methods: tuple[str, str, str]
) -> None:
    module = (
        "const DEFAULTS = { credentials: 'include' };\n"
        f"export const api = (url, init = {default}) => {{ {writes} return fetch(url, init); }};"
    )
    assert _wrapper_methods(scan_tree, "call", module) == methods


def test_a_method_written_on_a_default_from_outside_is_not_the_callers(scan_tree: Callable[..., Scan]) -> None:
    module = (
        "const DEFAULTS = { credentials: 'include' };\nDEFAULTS.method = 'PUT';\n"
        "export const api = (url, init = DEFAULTS) => fetch(url, init);"
    )
    assert _wrapper_methods(scan_tree, "call", module) == ("UNKNOWN", "POST", "PUT")


@pytest.mark.parametrize("nothing", ["undefined", "void 0"])
@pytest.mark.parametrize(
    ("module", "methods"),
    [
        (_DEFAULTING + "export const api = (url, init) => send(url, {nothing});", _PUT_STAYS),
        (_DEFAULTING + "export const api = (url, init) => send(url, init || {nothing});", ("UNKNOWN", "POST", "PUT")),
        ("export const api = (url, init) => fetch(url, {nothing});", ("GET", "UNKNOWN", "UNKNOWN")),
        ("export const api = (url, init) => fetch(url, init || {nothing});", _AS_CALLED),
    ],
    ids=["to-a-helper", "or-to-a-helper", "to-fetch", "or-to-fetch"],
)
def test_void_is_no_init_as_undefined_is(
    scan_tree: Callable[..., Scan], nothing: str, module: str, methods: tuple[str, str, str]
) -> None:
    assert _wrapper_methods(scan_tree, "call", module.replace("{nothing}", nothing)) == methods


def _layers_over_a_circle(base: str) -> str:
    """17 helpers, each passing on to the one before, over ``base``."""
    layers = "".join(f"const h{i} = (u, i) => h{i - 1}(u, i);\n" for i in range(1, 18))
    return base + layers + _wrapper_module("".join(f"h{i}(url, init); " for i in range(17, 0, -1)))


def _calling_one_another(count: int, *, later_only: bool = False) -> str:
    helpers = ""
    for i in range(count):
        called = "".join(f"f{j}(u, o); " for j in range(i + 1 if later_only else 0, count) if j != i)
        helpers += f"function f{i}(u, o) {{ {called}}}\n"
    return helpers + _wrapper_module("".join(f"f{i}(url, init); " for i in range(count)) + "return fetch(url, init);")


HELPER_CIRCLES = {
    # A helper that calls itself and makes a second request is read again by no layer above it.
    "layers-over-one": (
        _layers_over_a_circle("const h0 = (u, i) => { if (u) return h0(u, i); fetch('/x'); return fetch(u, i); };\n"),
        _layers_over_a_circle("const h0 = (u, i) => fetch(u, i);\n"),
    ),
    # Each order is one way through, against no circle to go round.
    "all-one-another": (_calling_one_another(7), _calling_one_another(7, later_only=True)),
    # The first helper of each question keeps its answer, against one asked again by every call to it.
    "many-that-all-call-one-another": (_calling_one_another(24), _calling_one_another(24, later_only=True)),
}


@pytest.mark.scaling
@pytest.mark.parametrize(("hard", "easy"), HELPER_CIRCLES.values(), ids=HELPER_CIRCLES)
def test_helpers_in_a_circle_are_not_read_in_every_order(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, hard: str, easy: str
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    frontend = replace(JS_FRONTEND, clients=(FETCH_SPEC, client))

    def written(name: str, module: str) -> Path:
        write_tree(tmp_path / name, {"lib/api.js": module + "\n"})
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, frontend, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert not [p for p in result.problems if p.kind == "analysis_failed"]

    assert_child_costs_like(written("hard", hard), written("easy", easy), scan, max_ratio=3.0)


# A `var` that a pattern fills at the top of a file, or in a block there, has no function around it.
_FILLED = {
    "property": "var method;\n({ method } = window.app);\n",
    "rest": "var a, rest;\n({ a, ...rest } = window.app);\n",
}
_USED = {"property": "fetch(u, { method, ...i })", "rest": "fetch(u, { ...rest, ...i })"}
_IMPORTED = "import { api } from '../lib/api.js';\n"
_FILLING_FILES = {
    "at-the-top": ("{filled}export const api = (u, i) => {used};\n", _IMPORTED),
    "in-a-block": ("{{\n{filled}}}\nexport const api = (u, i) => {used};\n", _IMPORTED),
    "commonjs": ("{filled}exports.api = (u, i) => {used};\n", "const { api } = require('../lib/api.js');\n"),
}


@pytest.mark.parametrize("form", _FILLING_FILES)
@pytest.mark.parametrize("taken", _FILLED)
def test_a_var_a_pattern_fills_at_the_top_of_a_file_is_read(
    scan_tree: Callable[..., Scan], taken: str, form: str
) -> None:
    module, imported = _FILLING_FILES[form]
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    tree = {
        "lib/api.js": module.format(filled=_FILLED[taken], used=_USED[taken]),
        "app/use.js": imported + "api('/a');\nfetch('/plain');\n",
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert not scan.kinds("analysis_failed")
    assert _methods_by_path(scan) == {"/a": "UNKNOWN", "/plain": "GET"}


# Clients rewritten in ways that stay valid and reach the places where a node may be missing: the top of a file,
# holes, empty patterns and bodies, overloads. Asserted only that every file is read and every call listed.
_ODD = (
    "var _a, _i; [, _a] = [0, 1]; [] = []; ({} = window.o); const {} = {}; for (const {} of []) {} "
    "try {} catch ({}) {} ({ ...init } = {}); [...init] = []; for (init of []) {} "
    "({ method: [init.method] = [] } = {}); delete init?.method; "
)
_TAKEN = "var defaults, extra, method;\n({ defaults, ...extra } = window.app);\n[, method] = [];\n"
_USES = "if (defaults) init = { ...defaults, ...extra, ...init }; if (method) init.method = method; "


def _required(head: str) -> str:
    return re.sub(r"import (\{[^}]*\}|\w+) from ('[^']+');", r"const \1 = require(\2);", head)


_REWRITES = {
    "taken-at-the-top": lambda head, body: f"{_TAKEN}{_wrapper_module((head, _USES + body))}",
    "taken-in-a-commonjs-file": lambda head, body: (
        f"{_TAKEN}{_required(head)}exports.api = async function (url, init = {{}}) {{ {_USES}{body} }};"
    ),
    "statements-at-the-top": lambda head, body: (
        f"{head}var url, init = {{}};\n{re.sub(r'\breturn\b', 'void', body)}\n"
        "export function api(u, i) { return fetch(url, init); }"
    ),
    "odd-patterns": lambda head, body: _wrapper_module((head, _ODD + body)) + "\nexport function idle() {}",
    "overloads": lambda head, body: (
        "export function api(url: string): Promise<any>;\nexport function api(url: string, init: any): Promise<any>;\n"
        + _wrapper_module((head, body))
    ),
}


@pytest.mark.parametrize("rewrite", _REWRITES)
def test_a_client_rewritten_is_still_read(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, rewrite: str
) -> None:
    written = [*CALL_WRAPPERS.values(), *(body for body, _ in SPREAD_CHANGES.values())]
    written = [body if isinstance(body, tuple) else ("", body) for body in written]
    written += [(head, body) for head, body, _ in HELPER_SENDS.values()]
    suffix = "ts" if rewrite == "overloads" else "js"
    files = {"lib/send.js": "export " + _SEND_ON}
    clients = [FETCH_SPEC]
    for number, (head, body) in enumerate(written):
        files[f"lib/w{number}.{suffix}"] = _REWRITES[rewrite](head, body) + "\n"
        files[f"cases/w{number}.js"] = f"import {{ api }} from '../lib/w{number}.js';\napi('/a{number}');\n"
        clients.append(replace(_WRAPPER_CLIENTS["call"], module=f"frontend/lib/w{number}.{suffix}"))
    repo = git_init(tmp_path / "repo")
    write_tree(repo, files)
    for propose in (False, True):
        frontend = replace(JS_FRONTEND, clients=tuple(clients))
        result = route_map.scan_frontend(repo, frontend, typescript_toolchain, propose_wrappers=propose)
        assert isinstance(result, route_map.FrontendScan), result
        assert not [p for p in result.problems if p.kind in {"analysis_failed", "parse_failed"}]
        assert {f"/a{number}" for number in range(len(written))} <= {
            render(url) for c in result.calls for url in c["urls"]
        }


METHOD_AGAINST_A_CONSTANT = {
    "a const object": ('const Method = { GET: "GET" };\n', "method === Method.GET", True),
    "a frozen object": ('const Method = Object.freeze({ GET: "GET" });\n', "method === Method.GET", True),
    "an enum": ('enum Method {\n  GET = "GET",\n}\n', "method === Method.GET", True),
    "an imported object": ('import { Method } from "./method";\n', "Method.GET === method", True),
    "a const": ('const GET = "GET";\n', "method === GET", True),
    "a const on the left": ('const GET = "GET";\n', "!(GET !== method)", True),
    "a fallback from a constant": (
        'const Method = { GET: "GET" };\n',
        "(init.method || Method.GET) === Method.GET",
        True,
    ),
    "a constant the program writes": (
        'const Method = { GET: "GET" };\nMethod.GET = "PUT";\n',
        "method === Method.GET",
        False,
    ),
    "a set": ('const SAFE = new Set(["GET"]);\n', "SAFE.has(method)", False),
    "a position in a list": ('const SAFE = ["GET"];\n', "SAFE.indexOf(method) >= 0", False),
    "a pattern": ("", "/^GET$/.test(method)", False),
    "a helper": ('const isGet = (o) => !o.method || o.method === "GET";\n', "isGet(init)", False),
}


def _method_scan(scan_tree: Callable[..., Scan], source: str) -> list[str]:
    client = _shape_client("call", "lib/api.ts", "api", url_arg=0, init_arg=1)
    tree = {
        "lib/api.ts": source,
        "lib/method.ts": 'export const Method = { GET: "GET" };\n',
        "use.ts": 'import { api } from "./lib/api";\napi("/a");\napi("/a", { method: "PUT" });\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    return [c["method"] for c in scan.calls if c["file"] == "frontend/use.ts"]


@pytest.mark.parametrize("name", METHOD_AGAINST_A_CONSTANT)
def test_a_method_is_compared_with_a_constant_as_with_the_string_it_holds(
    scan_tree: Callable[..., Scan], name: str
) -> None:
    head, test, read = METHOD_AGAINST_A_CONSTANT[name]
    source = (
        f'{head}export function api(url, init = {{}}) {{\n  const method = init.method || "GET";\n'
        f'  if ({test}) return fetch(url, init);\n  return fetch(url, {{ ...init, method: "PATCH" }});\n}}\n'
    )
    assert _method_scan(scan_tree, source) == ["GET" if read else "UNKNOWN", "UNKNOWN"]


def test_a_case_that_names_a_constant_is_read(scan_tree: Callable[..., Scan]) -> None:
    source = (
        'const Method = { PUT: "PUT" };\nexport function api(url, init = {}) {\n  switch (init.method) {\n'
        "    case Method.PUT:\n      return fetch(url, init);\n    default:\n"
        '      return fetch(url, { ...init, method: "PATCH" });\n  }\n}\n'
    )
    assert _method_scan(scan_tree, source) == ["UNKNOWN", "PUT"]


# What a client does to its init `o` around the test of a member that makes it POST, and the method of `api("/a")`.
# A write that stands after the test, in the client's own function, is not one the test sees.
WRITTEN_AROUND_THE_TEST = {
    "made again after it": ('if (o.body) o.method = "POST";\n  o.body = JSON.stringify(o.body);', "GET"),
    "set after it": ('if (o.admin) o.method = "POST";\n  o.admin = false;', "GET"),
    "made again on a copy": (
        'const c = { ...o };\n  if (c.body) c.method = "POST";\n  c.body = JSON.stringify(c.body);\n  o = c;',
        "GET",
    ),
    "after a test with in": ('if ("body" in o) o.method = "POST";\n  o.body = null;', "GET"),
    "in a loop with it": (
        'for (const x of [1, 2]) {\n    if (o.body) o.method = "POST";\n    o.body = "b";\n  }',
        "UNKNOWN",
    ),
    "before the function that tests runs": (
        'const fill = () => {\n    if (o.body) o.method = "POST";\n  };\n  o.body = "b";\n  fill();',
        "UNKNOWN",
    ),
    "in a function the test follows": (
        'const fill = () => {\n    o.body = "b";\n  };\n  fill();\n  if (o.body) o.method = "POST";',
        "UNKNOWN",
    ),
}


@pytest.mark.parametrize("name", WRITTEN_AROUND_THE_TEST)
def test_a_write_after_a_test_does_not_leave_it_undecided(scan_tree: Callable[..., Scan], name: str) -> None:
    body, method = WRITTEN_AROUND_THE_TEST[name]
    source = f"export function api(url, o = {{}}) {{\n  {body}\n  return fetch(url, o);\n}}\n"
    client = _shape_client("call", "lib/api.js", "api", url_arg=0, init_arg=1)
    use = 'import { api } from "./lib/api.js";\napi("/a");\n'
    scan = scan_tree({"lib/api.js": source, "use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/use.js"] == [method]


@pytest.mark.parametrize("call", ['api("/a")', 'api("/a", {})'])
def test_writes_that_need_each_others_members_are_each_read_once(scan_tree: Callable[..., Scan], call: str) -> None:
    """Twice written, each member needs the one before: read once per path, this chain does not end."""
    links = 24
    writes = "".join(f"  if (c.m{i}) c.m{i + 1} = 1;\n  if (c.m{i}) c.m{i + 1} = 2;\n" for i in range(links))
    source = (
        "export function api(url, init) {\n  const c = { ...init };\n"
        f'{writes}  if (c.m{links}) c.method = "POST";\n  return fetch(url, c);\n}}\n'
    )
    client = _shape_client("call", "lib/api.js", "api", url_arg=0, init_arg=1)
    tree = {"lib/api.js": source, "use.js": f'import {{ api }} from "./lib/api.js";\n{call};\n'}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/use.js"] == ["GET"]


def _dump_routes(*args: str | Path) -> int:
    return cli.main(["dump", "routes", *map(str, args)])


def test_cli_json_exit_code_and_stderr_name_each_lost_piece(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    lost = diagnostic(
        "read_failed",
        stage="frontend routes",
        step="read file",
        file="frontend/app/x.ts",
        exc=PermissionError(13, "Permission denied"),
    )
    monkeypatch.setattr(
        route_map,
        "compute_routes",
        lambda repo_root, config: route_map.build_routes(model(live("GET", "/a", 0), diagnostics=(lost,)), scan_of()),
    )
    code = _dump_routes("--json", "--repo-root", make_repo(tmp_path))
    out, err = capsys.readouterr()
    assert code == 2
    assert json.loads(out)["complete"] is False
    assert "frontend/app/x.ts: could not read file (PermissionError" in err
    assert "could not parse" not in err


def test_cli_refuses_a_too_old_interpreter(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    repo = make_repo(tmp_path)
    (repo / "backend" / ".python-version").write_text("99.0\n", encoding="utf-8")
    monkeypatch.setattr(route_map, "compute_routes", lambda *_: pytest.fail("analysis must not run"))
    assert _dump_routes("--json", "--repo-root", repo) == 1
    assert "older than the repo minimum 99.0" in capsys.readouterr().err


def test_cli_names_a_checkout_git_cannot_list(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    repo = make_repo(tmp_path, MINIMAL_CONFIG + API_CLIENTS_CONFIG)
    (repo / "backend" / "service_backend" / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")
    assert _dump_routes("--json", "--repo-root", repo) == 2
    assert "git" in capsys.readouterr().err


def test_cli_text_report_leads_with_banners(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    lim = limitation("opaque_router_call", stage="backend", file="backend/main.py", line=764, message="app escapes")
    monkeypatch.setattr(
        route_map,
        "compute_routes",
        lambda repo_root, config: route_map.build_routes(
            model(live("GET", "/a", 0), limitations=(lim,)),
            scan_of(call([{"text": "/a"}], function="getA", def_line=3, line=4)),
        ),
    )
    assert _dump_routes("--repo-root", make_repo(tmp_path)) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("ⓘ 1 analysis limitation")
    assert "getA()  [frontend/lib/api.ts:def 3 · call 4]" in out
    assert "Coverage:        100.0% of backend routes" in out


def _unavailable_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    unavailable = route_map.FrontendUnavailable(
        "frontend/node_modules is missing",
        "frontend/node_modules",
        "run `npm install` in frontend",
        code="frontend_not_found",
    )
    monkeypatch.setattr(
        route_map,
        "compute_routes",
        lambda repo_root, config: route_map.build_routes(model(live("GET", "/a", 0)), unavailable),
    )


def test_cli_unmatched_refuses_to_list_orphans_when_the_frontend_was_not_analyzed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _unavailable_routes(monkeypatch)
    assert _dump_routes("--unmatched", "--repo-root", make_repo(tmp_path)) == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err == (
        "stack-intel: dump routes --unmatched: the frontend could not be analyzed, and backend-only and frontend-only "
        "lists need both sides: frontend/node_modules is missing. Fix: run `npm install` in frontend\n"
    )


def test_cli_plain_dump_still_lists_the_backend_routes_when_the_frontend_was_not_analyzed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _unavailable_routes(monkeypatch)
    assert _dump_routes("--repo-root", make_repo(tmp_path)) == 2
    assert "GET     /a" in capsys.readouterr().out


def test_cli_text_report_prints_the_incomplete_banner_once_on_stdout(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    lost = diagnostic(
        "read_failed",
        stage="frontend routes",
        step="read file",
        file="frontend/app/x.ts",
        exc=PermissionError(13, "Permission denied"),
    )
    monkeypatch.setattr(
        route_map,
        "compute_routes",
        lambda repo_root, config: route_map.build_routes(model(live("GET", "/a", 0), diagnostics=(lost,)), scan_of()),
    )
    assert _dump_routes("--repo-root", make_repo(tmp_path)) == 2
    out, err = capsys.readouterr()
    assert out.splitlines()[0].startswith("⚠ INCOMPLETE")
    assert out.count("INCOMPLETE") == 1
    assert "INCOMPLETE" not in err
    assert "frontend/app/x.ts: could not read file (PermissionError" in err


def test_cli_json_keeps_the_incomplete_banner_on_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    lost = diagnostic(
        "read_failed", stage="frontend routes", step="read file", file="frontend/app/x.ts", message="unreadable"
    )
    monkeypatch.setattr(
        route_map,
        "compute_routes",
        lambda repo_root, config: route_map.build_routes(model(live("GET", "/a", 0), diagnostics=(lost,)), scan_of()),
    )
    assert _dump_routes("--json", "--repo-root", make_repo(tmp_path)) == 2
    out, err = capsys.readouterr()
    assert "INCOMPLETE" not in out
    assert err.count("INCOMPLETE") == 1


def test_compute_routes_overlaps_the_scan_with_the_backend_build(
    tmp_path: Path, typescript_toolchain: ts_bridge.Toolchain
) -> None:
    write_tree(tmp_path, base_tree('export async function getA() { return apiJson<X>("/a"); }\n'))
    result = route_map.compute_routes(
        tmp_path,
        CONFIG,
        toolchain=typescript_toolchain,
        model_builder=lambda root, backend: model(live("GET", "/a", 0)),
    )
    assert result["complete"] is True
    assert [(m["frontend"]["function"], m["backend"]["path"]) for m in result["matches"]] == [("getA", "/a")]


def test_cli_matches_a_configured_repository_from_any_cwd(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    repo = git_init(make_repo(tmp_path, MINIMAL_CONFIG + API_CLIENTS_CONFIG))
    app = repo / "backend" / "service_backend" / "main.py"
    app.write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n\n@app.get('/a')\ndef get_a(): ...\n\n"
        "@app.get('/unused')\ndef get_unused(): ...\n",
        encoding="utf-8",
    )
    (repo / "frontend" / "lib" / "api.ts").write_text(
        CLIENTS_TS + 'export async function getA() { return apiJson<X>("/a"); }\n', encoding="utf-8"
    )
    (repo / "frontend" / "tsconfig.json").write_text(TSCONFIG, encoding="utf-8")
    env = {**os.environ, ts_bridge.TS_DIR_ENV: str(typescript_toolchain.typescript_dir)}
    proc = subprocess.run(
        [sys.executable, "-m", "stack_intel.cli", "dump", "routes", "--json", "--repo-root", str(repo)],
        cwd="/",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=300,
        check=False,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == 3
    assert payload["complete"] is True
    assert [(m["backend"]["path"], m["frontend"]["function"]) for m in payload["matches"]] == [("/a", "getA")]
    assert [r["path"] for r in payload["backend_only"]] == ["/unused"]


def test_matching_uses_the_include_snapshot_reachability(tmp_path: Path) -> None:
    """A route registered on an included router by a function nothing calls at
    import is not served through that include, so a call to it is frontend-only;
    a lambda the analysis cannot order keeps its route, listed as deferred and reported.
    """
    import textwrap

    from stack_intel.router_graph import build_backend_model

    sources = {
        "pkg/__init__.py": "",
        "pkg/main.py": """
            from fastapi import APIRouter, FastAPI
            child = APIRouter()
            def handler(): ...
            child.add_api_route("/early", handler)
            hook = lambda: child.add_api_route("/hooked", handler)
            app = FastAPI()
            app.include_router(child, prefix="/c")
            def later():
                child.add_api_route("/late", handler)
            """,
    }
    for rel, source in sources.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")
    backend = build_backend_model(tmp_path, "pkg", "pkg.main:app", tmp_path, include_model=_COPY)
    scan = scan_of(
        call([{"text": "/c/early"}], line=1),
        call([{"text": "/c/hooked"}], line=2),
        call([{"text": "/c/late"}], line=3),
    )
    result = route_map.build_routes(backend, scan)
    assert [(r["path"], r["mount"]) for r in result["backend_routes"]] == [
        ("/c/early", "static"),
        ("/c/hooked", "deferred"),
    ]
    assert [m["backend"]["path"] for m in result["matches"]] == ["/c/early", "/c/hooked"]
    assert [r["path"] for r in result["frontend_only"]] == ["/c/late"]
    messages = [
        lim["message"] for lim in result["analysis_limitations"] if lim["kind"] == "deferred_route_registration"
    ]
    assert any("child.add_api_route(...) runs inside later()" in m and "not served" in m for m in messages)
    assert any("child.add_api_route(...)" in m and "lazily" in m for m in messages)


@pytest.mark.parametrize(
    "runs_it",
    [
        "go = later\ngo()\n",
        "def call(f):\n    f()\ncall(later)\n",
        "HOOKS = [later]\nfor hook in HOOKS:\n    hook()\n",
        'globals()["later"]()\n',
    ],
)
def test_a_function_run_at_import_other_than_by_a_followed_call_keeps_its_route(tmp_path: Path, runs_it: str) -> None:
    """Code the analysis does not follow may run the function at import before
    the include, so its route stays listed (deferred) and matched, never dropped.
    """
    source = (
        "from fastapi import APIRouter, FastAPI\n"
        "child = APIRouter()\n"
        "def handler(): ...\n"
        "def later():\n"
        '    child.add_api_route("/late", handler)\n'
        f"{runs_it}"
        "app = FastAPI()\n"
        'app.include_router(child, prefix="/c")\n'
    )
    from stack_intel.router_graph import build_backend_model

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "main.py").write_text(source, encoding="utf-8")
    backend = build_backend_model(tmp_path, "pkg", "pkg.main:app", tmp_path, include_model=_COPY)
    result = route_map.build_routes(backend, scan_of(call([{"text": "/c/late"}])))
    assert [(r["path"], r["mount"]) for r in result["backend_routes"]] == [("/c/late", "deferred")]
    assert [m["backend"]["path"] for m in result["matches"]] == ["/c/late"]
    assert result["frontend_only"] == []
    (lim,) = [lim for lim in result["analysis_limitations"] if lim["kind"] == "deferred_route_registration"]
    assert "whether and when it runs is unknown" in lim["message"]


def test_a_methods_none_route_matches_only_get(tmp_path: Path) -> None:
    """``methods=None`` is GET at runtime, so a POST call to the path is frontend-only."""
    from stack_intel.router_graph import build_backend_model

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "main.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\ndef h(): ...\napp.add_api_route('/x', h, methods=None)\n",
        encoding="utf-8",
    )
    backend = build_backend_model(tmp_path, "pkg", "pkg.main:app", tmp_path, include_model=_COPY)
    scan = scan_of(call([{"text": "/x"}], line=1), call([{"text": "/x"}], line=2, method="POST"))
    result = route_map.build_routes(backend, scan)
    assert [(m["backend"]["method"], m["frontend"]["method"]) for m in result["matches"]] == [("GET", "GET")]
    assert [(r["method"], r["path"]) for r in result["frontend_only"]] == [("POST", "/x")]


def test_report_names_the_summary_figures_findings_can_move() -> None:
    import io

    lim = limitation("asgi_mount", stage="build router graph", file="m.py", line=2, message="m")
    scan = scan_of(call([{"text": "/a"}], function="fa"))
    result = route_map.build_routes(model(live("GET", "/a", 0), live("GET", "/b", 1), limitations=(lim,)), scan)
    out = io.StringIO()
    route_map.print_report(result, out=out)
    assert (
        out.getvalue()
        .rstrip()
        .endswith(
            "  Bounds:          backend_routes at least, matched_routes not bounded, matched_calls at most, "
            "match_rows not bounded, backend_only at least, frontend_only at least, coverage_pct not bounded "
            "(the findings above can move them)"
        )
    )
    clean = io.StringIO()
    route_map.print_report(route_map.build_routes(model(live("GET", "/a", 0)), scan), out=clean)
    assert "Bounds:" not in clean.getvalue()


@pytest.mark.parametrize(
    ("config", "needs"),
    [
        (
            BACKEND_ONLY_CONFIG,
            "the [frontend] table, and .stack-intel/config.toml has none. Fix: add [frontend] with root and tsconfig.",
        ),
        (
            DOCS_ONLY_CONFIG,
            (
                "the [backend] and [frontend] tables, and .stack-intel/config.toml has neither. "
                "Fix: add [backend] with root and app; add [frontend] with root and tsconfig."
            ),
        ),
    ],
)
def test_cli_without_both_sides_says_which_table_is_missing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, config: str, needs: str
) -> None:
    (tmp_path / ".stack-intel").mkdir()
    (tmp_path / ".stack-intel" / "config.toml").write_text(config, encoding="utf-8")
    assert _dump_routes("--repo-root", tmp_path) == 1
    assert capsys.readouterr().err == f"stack-intel: dump routes needs {needs}\n"


FETCH_SPEC = ClientSpec(kind="global", name="fetch", url_arg=0, init_arg=1, same_origin_only=True)
AXIOS_API = ClientSpec(kind="instance", module="frontend/lib/http.ts", export="api", base_path="/api")
PROPOSE_FRONTEND = replace(FRONTEND, clients=(FETCH_SPEC,))
EXAMPLE_ONE = """\
export async function apiFetch(url: string, init?: RequestInit): Promise<Response> {
  const res = await fetch(url, init);
  if (res.status === 401) await fetch("/auth/refresh", { method: "POST" });
  return res;
}
export const getMe = () => apiFetch("/me");
export const saveMe = (body: string) => apiFetch("/me", { method: "PUT", body });
export const getUser = (id: string) => apiFetch(`/users/${id}`);
"""
CHAIN = """\
async function apiRequest(url: string, init?: RequestInit): Promise<Response> {
  return fetch(url, init);
}
export async function apiJson<T>(url: string, init: RequestInit = {}): Promise<T> {
  const res = await apiRequest(url, { ...init, headers: { "content-type": "application/json" } });
  return (await res.json()) as T;
}
export const listItems = () => apiJson("/items");
export const addItem = () => apiJson("/items", { method: "POST" });
"""
UPLOAD = (
    'import { apiRequest } from "./chain";\n'
    'export const upload = (f: FormData) => apiRequest("/upload", { method: "POST", body: f });\n'
)
INSTANCE = """\
import axios from "axios";
export const api = axios.create({ baseURL: "/api" });
export function apiGet(url: string) {
  return api.get(url);
}
export const items = () => apiGet("/items");
"""
REFUSED = """\
export function withQuery(url: string) {
  return fetch(url + "?x=1");
}
export const client = {
  get(url: string) {
    return fetch(url);
  },
};
export function apiPost(url: string, body: unknown) {
  return fetch(url, { method: "POST", body: JSON.stringify(body) });
}
export function hostFetch(path: string) {
  return fetch(`${window.API}${path}`);
}
export function request(opts: { target: { url: string } }) {
  return fetch(opts.target.url);
}
export function moved(url: string, init?: RequestInit) {
  url = url.trim();
  return fetch(url, init);
}
export function makeLoader() {
  return (url: string) => fetch(url);
}
"""


@pytest.fixture(scope="module")
def propose_tree(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path_factory: pytest.TempPathFactory
) -> Callable[..., route_map.FrontendScan]:
    def run(tree: Mapping[str, str], frontend: FrontendConfig = PROPOSE_FRONTEND) -> route_map.FrontendScan:
        repo = tmp_path_factory.mktemp("propose")
        write_tree(repo, {"tsconfig.json": TSCONFIG, **tree})
        scan = route_map.scan_frontend(repo, frontend, typescript_toolchain, propose_wrappers=True)
        assert isinstance(scan, route_map.FrontendScan), scan
        return scan

    return run


def _wrappers(scan: route_map.FrontendScan) -> dict[str, route_map.Wrapper]:
    return {w.export: w for w in scan.wrappers}


# `init` reads with `fetch` configured and may write only the client, so the scan of that client alone must read a held
# `fetch` as `init` did. `init` refuses, unproven, where the init goes to what only may hold `fetch`; the scan of a
# client written by hand reads that as its request.
@pytest.mark.parametrize(
    ("sends", "proposed", "method"),
    [
        ('(o.go("/log", { method: "POST" }), fetch(u, i))', True, "DELETE"),
        ('(u.startsWith("/b") ? o.go(u, { ...i, method: "PUT" }) : fetch(u, i))', False, "UNKNOWN"),
        ('(u.startsWith("/b") ? o.go(u, i) : fetch(u, i))', False, "DELETE"),
    ],
    ids=["another-request", "changed", "passed-on"],
)
def test_the_scan_of_a_client_alone_reads_a_held_fetch_as_init_does(
    propose_tree: Callable[..., route_map.FrontendScan],
    scan_tree: Callable[..., Scan],
    sends: str,
    proposed: bool,
    method: str,
) -> None:
    api = f"const o = {{ go: fetch }};\nexport const api = (u: string, i?: RequestInit) => {sends};\n"
    use = 'import { api } from "./api";\nexport const a = () => api("/a", { method: "DELETE" });\n'
    tree = {"lib/api.ts": api, "lib/use.ts": use}
    assert ("api" in _wrappers(propose_tree(tree))) is proposed
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="api", url_arg=0, init_arg=1)
    scan = scan_tree({"tsconfig.json": TSCONFIG, **tree}, replace(FRONTEND, clients=(client,)))
    assert [(c["method"], render(u)) for c in scan.calls for u in c["urls"]] == [(method, "/a")]


def test_a_fetch_wrapper_called_by_per_endpoint_functions_is_proposed(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    scan = propose_tree({"lib/api.ts": EXAMPLE_ONE})
    assert scan.refused_wrappers == ()
    assert scan.wrappers == (route_map.Wrapper("frontend/lib/api.ts", "apiFetch", 0, 1, "GET", "", ("fetch",), 1, 3),)


# Wrappers `init` proposes: the URL prefixed by an assignment, and a wrapper named after the method it calls `fetch` by.
PREFIXING_WRAPPERS = {
    'export function send(url: string) {\n  url = "/api" + url;\n  return fetch(url);\n}\n': ("send", "/api"),
    "export function send(url: string) {\n  url = `/api${url}`;\n  return fetch(url);\n}\n": ("send", "/api"),
    'export function send(url: string) {\n  url = "/v1" + url;\n  url = "/api" + url;\n  return fetch(url);\n}\n': (
        "send",
        "/api/v1",
    ),
    "export function call(url: string, init?: RequestInit) {\n  return fetch.call(window, url, init);\n}\n": (
        "call",
        "",
    ),
    "export function apply(url: string, init?: RequestInit) {\n  return window.fetch.call(window, url, init);\n}\n": (
        "apply",
        "",
    ),
}


@pytest.mark.parametrize("source", PREFIXING_WRAPPERS)
def test_a_wrapper_that_prefixes_by_assignment_or_shares_a_method_name_is_proposed(
    propose_tree: Callable[..., route_map.FrontendScan], source: str
) -> None:
    export, base_path = PREFIXING_WRAPPERS[source]
    call = f'import {{ {export} }} from "../lib/api";\nexport const go = () => {export}("/a");\n'
    scan = propose_tree({"lib/api.ts": source, "app/use.ts": call})
    assert scan.refused_wrappers == ()
    assert [(w.export, w.base_path) for w in scan.wrappers] == [(export, base_path)]


def test_an_array_pattern_hole_does_not_lose_the_file_the_wrapper_search_reads(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    holes = (
        "function render(label: string) {\n  return label;\n}\n"
        "const PAIRS: [string, string][] = [];\n"
        "export const labels = PAIRS.map(([, label]) => render(label));\n"
    )
    fallback = "export const pick = (impl?: typeof fetch) => impl ?? fetch;\n"
    scan = propose_tree({"lib/api.ts": EXAMPLE_ONE + fallback, "lib/holes.ts": holes})
    assert [p.message for p in scan.problems if p.kind == "analysis_failed"] == []
    assert [w.export for w in scan.wrappers] == ["apiFetch"]


def test_a_chain_proposes_the_outermost_wrapper_that_still_takes_a_url(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    wrappers = _wrappers(
        propose_tree({"lib/chain.ts": CHAIN.replace("async function apiRequest", "export async function apiRequest")})
    )
    assert wrappers["apiJson"] == route_map.Wrapper(
        "frontend/lib/chain.ts",
        "apiJson",
        0,
        1,
        "GET",
        "",
        ("apiRequest", "fetch"),
        4,
        2,
        inners=(("frontend/lib/chain.ts", "apiRequest", None),),
    )
    assert wrappers["apiRequest"].endpoint_calls == 0


def test_a_direct_call_of_the_inner_wrapper_proposes_it_too(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    chain = CHAIN.replace("async function apiRequest", "export async function apiRequest")
    wrappers = _wrappers(propose_tree({"lib/chain.ts": chain, "lib/upload.ts": UPLOAD}))
    assert (wrappers["apiJson"].endpoint_calls, wrappers["apiRequest"].endpoint_calls) == (2, 1)


def test_a_wrapper_of_an_instance_verb_takes_its_method_and_base(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    frontend = replace(FRONTEND, clients=(AXIOS_API,))
    scan = propose_tree({"lib/http.ts": INSTANCE}, frontend)
    assert scan.wrappers == (route_map.Wrapper("frontend/lib/http.ts", "apiGet", 0, 1, "GET", "/api", ("api",), 3, 1),)


# Wrappers that are a file's default export and have no name: a config names one with `export = "default"`.
UNNAMED_DEFAULTS = {
    "an arrow": 'export default (p, i) => fetch("/v1" + p, i);\n',
    "a function": 'export default function (p, i) {\n  return fetch("/v1" + p, i);\n}\n',
    "an async function": "export default async function (p, i) {\n  return fetch(`/v1${p}`, i);\n}\n",
    "a function expression in parentheses": 'export default (function (p, i) {\n  return fetch("/v1" + p, i);\n});\n',
    "over a named wrapper": ('const send = (p, i) => fetch("/v1" + p, i);\nexport default (p, i) => send(p, i);\n'),
}
_USES_DEFAULT = (
    'import api from "./lib/api.js";\nexport const a = () => api("/a");\n'
    'export const b = () => api("/b", { method: "POST" });\n'
)


@pytest.mark.parametrize("name", UNNAMED_DEFAULTS)
def test_an_unnamed_default_export_is_proposed_and_read_as_proposed(
    propose_tree: Callable[..., route_map.FrontendScan], scan_tree: Callable[..., Scan], name: str
) -> None:
    tree = {"lib/api.js": UNNAMED_DEFAULTS[name], "use.js": _USES_DEFAULT}
    proposed = propose_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC,)))
    assert proposed.refused_wrappers == ()
    [wrapper] = [w for w in proposed.wrappers if w.module == "frontend/lib/api.js" and w.export == "default"]
    assert (wrapper.url_arg, wrapper.init_arg, wrapper.base_path, wrapper.endpoint_calls) == (0, 1, "/v1", 2)
    written = _shape_client("call", "lib/api.js", "default", url_arg=0, init_arg=1, base_path="/v1")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, written)))
    rows = [(c["method"], render(u)) for c in scan.calls if c["file"] == "frontend/use.js" for u in c["urls"]]
    assert rows == [("GET", "/v1/a"), ("POST", "/v1/b")]
    assert [p.message for p in scan.problems if p.is_diagnostic and p.file != "frontend/lib/api.js"] == []
    assert _asked(scan.problems) == {}


@pytest.mark.parametrize("name", UNNAMED_DEFAULTS)
def test_an_unnamed_default_export_without_base_path_is_asked_for_it(scan_tree: Callable[..., Scan], name: str) -> None:
    tree = {"lib/api.js": UNNAMED_DEFAULTS[name], "use.js": _USES_DEFAULT}
    client = _shape_client("call", "lib/api.js", "default", url_arg=0, init_arg=1)
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert _asked(scan.problems) == {"default": "/v1"}


def test_a_wrapper_over_an_unnamed_default_export_is_proposed(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    tree = {
        "lib/api.js": 'export default (p, i) => fetch("/v1" + p, i);\n',
        "lib/items.js": 'import api from "./api.js";\nexport const items = (p) => api("/items" + p);\n',
        "use.js": 'import { items } from "./lib/items.js";\nexport const a = () => items("/a");\n',
    }
    scan = propose_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC,)))
    assert scan.refused_wrappers == ()
    assert {w.export: (w.base_path, w.via) for w in scan.wrappers} == {
        "default": ("/v1", ("fetch",)),
        "items": ("/v1/items", ("default", "fetch")),
    }


def test_a_literal_path_prefix_becomes_the_base_path(propose_tree: Callable[..., route_map.FrontendScan]) -> None:
    source = (
        "export function prefixed(path: string) {\n  return fetch(`/api${path}`);\n}\n"
        'export const ping = () => prefixed("/ping");\n'
    )
    scan = propose_tree({"lib/api.ts": source})
    assert scan.wrappers == (
        route_map.Wrapper("frontend/lib/api.ts", "prefixed", 0, 1, "GET", "/api", ("fetch",), 1, 1),
    )


def test_wrappers_no_config_expresses_are_refused_with_their_call(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    scan = propose_tree({"lib/api.ts": REFUSED})
    refused = {r.name: (r.line, r.why) for r in scan.refused_wrappers}
    assert refused == {
        "withQuery": (2, 'builds the URL it passes to fetch from its parameter `url` (`url + "?x=1"`)'),
        "get": (6, "passes its URL parameter to fetch, but is a method, which a client config cannot name"),
        "apiPost": (
            10,
            (
                "sets the method (POST) and takes more than its URL, so a client config would read its next argument "
                "as the init object"
            ),
        ),
        "hostFetch": (13, "passes `${window.API}${path}` to fetch, a URL that starts with a value init cannot read"),
        "request": (16, "takes its URL inside an object (`opts.target.url`), which a call client does not express"),
        "moved": (20, "assigns to its parameter `url` before passing it on"),
        "an unnamed function": (
            23,
            (
                "passes its URL parameter to fetch, but is a nested function or a returned closure, which a client "
                "config cannot name"
            ),
        ),
    }
    assert scan.wrappers == ()


def test_a_call_passing_more_than_the_url_to_a_wrapper_that_sets_its_method_refuses_it(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    source = 'export function apiGet(url: string) {\n  return fetch(url);\n}\nexport const a = () => apiGet("/a");\n'
    source += '// @ts-expect-error: one argument\nexport const b = () => apiGet("/b", { method: "POST" });\n'
    scan = propose_tree({"lib/api.ts": source})
    assert scan.wrappers == ()
    assert scan.refused_wrappers == (
        route_map.RefusedWrapper(
            "frontend/lib/api.ts",
            6,
            "apiGet",
            "sets the method (GET) and takes only its URL, but this call passes more",
        ),
    )


# A function that takes its URL inside an object, as each form reads it and its method: `(options position, url
# property, method property, default method, whether the method property holds the init)`.
OBJECT_URL_HELPERS = {
    "member": ("(o: Opts) => fetch(o.url)", (0, "url", None, "GET", False)),
    "destructured": ("({ url }: Opts) => fetch(url)", (0, "url", None, "GET", False)),
    "renamed": ("({ endpoint: target }: Opts) => fetch(target)", (0, "endpoint", None, "GET", False)),
    "taken-in-the-body": (
        "(o: Opts) => {\n  const { url } = o;\n  return fetch(url);\n}",
        (0, "url", None, "GET", False),
    ),
    "awaited": ("async (o: Opts) => (await fetch(o.url)).blob()", (0, "url", None, "GET", False)),
    "second-argument": ("(id: string, o: Opts) => fetch(o.url)", (1, "url", None, "GET", False)),
    "written-method": ('(o: Opts) => fetch(o.url, { method: "POST", body: o.body })', (0, "url", None, "POST", False)),
    "method-member": ("(o: Opts) => fetch(o.url, { method: o.verb })", (0, "url", "verb", "GET", False)),
    "method-or": ('(o: Opts) => fetch(o.url, { method: o.method ?? "POST" })', (0, "url", "method", "POST", False)),
    "method-recased": (
        '(o: Opts) => fetch(o.url, { method: o.method?.toUpperCase() || "PUT" })',
        (0, "url", "method", "PUT", False),
    ),
    "method-default": (
        '({ url, method = "POST" }: Opts) => fetch(url, { method })',
        (0, "url", "method", "POST", False),
    ),
    "object-as-init": ("(o: Opts) => fetch(o.url, o)", (0, "url", "method", "GET", False)),
    "rest-as-init": ("({ url, ...init }: Opts) => fetch(url, init)", (0, "url", "method", "GET", False)),
    "object-spread": (
        '(o: Opts) => fetch(o.url, { credentials: "include", ...o })',
        (0, "url", "method", "GET", False),
    ),
    "spread-over-a-method": (
        '({ url, ...rest }: Opts) => fetch(url, { method: "POST", ...rest })',
        (0, "url", "method", "POST", False),
    ),
    "rest-without-the-method": (
        "({ url, method, ...rest }: Opts) => fetch(url, rest)",
        (0, "url", None, "GET", False),
    ),
    "const-init": (
        "(o: Opts) => {\n  const init = { method: o.method, body: o.body };\n  return fetch(o.url, init);\n}",
        (0, "url", "method", "GET", False),
    ),
    "init-member": ("(o: Opts) => fetch(o.url, o.send)", (0, "url", "send", "GET", True)),
    "init-member-or-empty": ("(o: Opts) => fetch(o.url, o.send ?? {})", (0, "url", "send", "GET", True)),
    "init-destructured": ("({ url, send }: Opts) => fetch(url, send)", (0, "url", "send", "GET", True)),
    "init-member-spread": (
        '(o: Opts) => fetch(o.url, { method: "PUT", ...o.send })',
        (0, "url", "send", "PUT", True),
    ),
    "method-over-the-init-member": (
        '(o: Opts) => fetch(o.url, { ...o.send, method: "PUT" })',
        (0, "url", None, "PUT", False),
    ),
    "init-member-with-a-member-read": (
        "(o: Opts) => {\n  console.log(o.send?.headers);\n  return fetch(o.url, o.send);\n}",
        (0, "url", "send", "GET", True),
    ),
    "init-member-through-a-const-copy": (
        "(o: Opts) => {\n  const init = { ...o.send };\n  return fetch(o.url, init);\n}",
        (0, "url", "send", "GET", True),
    ),
    "sent-another-way-by-the-same-method": (
        (
            "(o: Opts) => {\n  if (o.body) navigator.sendBeacon(o.url, o.body);\n"
            '  return fetch(o.url, { method: "POST" });\n}'
        ),
        (0, "url", None, "POST", False),
    ),
}
# Where the helper is declared, and the name a `client` entry gives it.
OBJECT_URL_PLACES = {
    "exported-const": ("export const load = {helper};\n", "load"),
    "own-const": ("const load = {helper};\nexport const other = 1;\n", "load"),
    "default": ("export default {helper};\n", "default"),
}
_OPTS = (
    "export type Opts = { url: string; endpoint?: string; method?: string; verb?: string; body?: string;"
    " send?: RequestInit };\n"
)


@pytest.mark.parametrize("place", OBJECT_URL_PLACES)
@pytest.mark.parametrize(("helper", "read"), OBJECT_URL_HELPERS.values(), ids=OBJECT_URL_HELPERS)
def test_a_function_that_takes_its_url_inside_an_object_is_an_options_client(
    propose_tree: Callable[..., route_map.FrontendScan], helper: str, read: tuple[object, ...], place: str
) -> None:
    declared, name = OBJECT_URL_PLACES[place]
    scan = propose_tree({"lib/api.ts": _OPTS + declared.format(helper=helper)})
    assert scan.refused_wrappers == ()
    [wrapper] = scan.wrappers
    got = (
        wrapper.url_arg,
        wrapper.url_property,
        wrapper.method_property,
        wrapper.default_method,
        wrapper.nested_method,
    )
    assert (wrapper.export, got) == (name, read)


def test_a_function_declaration_that_takes_its_url_inside_an_object_is_an_options_client(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    api = (
        "export function download(o: { url: string }) {\n  return fetch(o.url);\n}\n"
        'export const a = () => download({ url: "/a" });\n'
    )
    [wrapper] = propose_tree({"lib/api.ts": api}).wrappers
    assert wrapper == route_map.Wrapper(
        "frontend/lib/api.ts", "download", 0, None, "GET", "", ("fetch",), 1, 1, url_property="url"
    )


def test_a_function_that_takes_its_url_inside_an_object_goes_through_an_instance_and_a_wrapper(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    api = (
        'import axios from "axios";\n'
        "export const send = (o: { url: string; data?: unknown }) => axios.post(o.url, o.data);\n"
        "export const based = (path: string, init?: RequestInit) => fetch(`/rest${path}`, init);\n"
        "export const sheet = (o: { url: string; send?: RequestInit }) => based(o.url, o.send);\n"
    )
    axios = ClientSpec(kind="instance", package="axios", export="default")
    scan = propose_tree({"lib/api.ts": api}, replace(PROPOSE_FRONTEND, clients=(FETCH_SPEC, axios)))
    found = {w.export: (w.default_method, w.method_property, w.base_path, w.via) for w in scan.wrappers}
    assert found["send"] == ("POST", None, "", ("axios",))
    assert found["sheet"] == ("GET", "send", "/rest", ("based", "fetch"))


_INSIDE = "takes its URL inside an object (`{url}`)"
_NO_METHOD = ", and the method it sends is not known"
_MAY_CHANGE = ", which may change what it sends"
_SENT_TWICE = " and may send its URL another way"
_SENDERS = (
    'import axios from "axios";\n'
    "declare const $: any;\n"
    'const upload = (to: string) => {\n  const x = new XMLHttpRequest();\n  x.open("POST", to);\n'
    "  x.send();\n};\n"
)
# What no `options` client expresses, or what init cannot prove of it.
UNPROPOSED_OBJECT_URL_HELPERS = {
    "method-of-a-test": (
        '(o: Opts) => fetch(o.url, { method: o.body ? "POST" : "GET" })',
        _INSIDE.format(url="o.url") + _NO_METHOD,
    ),
    "init-of-another-parameter": (
        "(o: Opts, init?: RequestInit) => fetch(o.url, init)",
        _INSIDE.format(url="o.url") + _NO_METHOD,
    ),
    "unread-spread": (
        "(o: Opts) => fetch(o.url, { ...defaults(), body: o.body })",
        _INSIDE.format(url="o.url") + _NO_METHOD,
    ),
    "method-and-init-members": (
        "(o: Opts) => fetch(o.url, { method: o.verb, ...o.send })",
        _INSIDE.format(url="o.url") + _NO_METHOD,
    ),
    "method-written": (
        '(o: Opts) => {\n  o.method = "POST";\n  return fetch(o.url, o);\n}',
        _INSIDE.format(url="o.url") + " and assigns to a member of `o`, which may change what it sends",
    ),
    "const-init-written": (
        '(o: Opts) => {\n  const init = { body: o.body };\n  init.method = "POST";\n  return fetch(o.url, init);\n}',
        _INSIDE.format(url="o.url") + _NO_METHOD,
    ),
    "init-member-written": (
        '(o: Opts) => {\n  o.send!.method = "PUT";\n  return fetch(o.url, o.send);\n}',
        _INSIDE.format(url="o.url") + " and assigns to a member of `o`, which may change what it sends",
    ),
    "handed-on": (
        "(o: Opts) => {\n  normalize(o);\n  return fetch(o.url);\n}",
        _INSIDE.format(url="o.url") + " and passes `o` to `normalize`, which may change what it sends",
    ),
    "url-written": (
        '(o: Opts) => {\n  o.url = "/v2" + o.url;\n  return fetch(o.url);\n}',
        "passes `o.url` to fetch, a URL that starts with a value init cannot read",
    ),
    "binding-reassigned": (
        '({ url }: Opts) => {\n  url = "/v2" + url;\n  return fetch(url);\n}',
        _INSIDE.format(url="url"),
    ),
    "two-properties": (
        "(o: Opts) => {\n  fetch(o.url);\n  return fetch(o.endpoint!);\n}",
        "passes its URL parameter on in two ways",
    ),
    "chain": ("(o: { a: Opts }) => fetch(o.a.url)", _INSIDE.format(url="o.a.url")),
    "url-with-a-default": (
        '({ url = "/a" }: Partial<Opts>) => fetch(url!)',
        _INSIDE.format(url="url!") + " with a default, which an options client does not express",
    ),
    "bound-init-written": (
        (
            "(o: Opts) => {\n  const { url, send = {} } = o;\n"
            '  if (o.body) send.method = "POST";\n  return fetch(url, send);\n}'
        ),
        _INSIDE.format(url="url") + " and assigns to a member of `send`" + _MAY_CHANGE,
    ),
    "bound-init-handed-on": (
        "(o: Opts) => {\n  const { url, send = {} } = o;\n  sign(send);\n  return fetch(url, send);\n}",
        _INSIDE.format(url="url") + " and passes `send` to `sign`" + _MAY_CHANGE,
    ),
    "parameter-bound-init-handed-on": (
        "({ url, send }: Opts) => {\n  sign(send);\n  return fetch(url, send);\n}",
        _INSIDE.format(url="url") + " and passes `send` to `sign`" + _MAY_CHANGE,
    ),
    "init-member-handed-on": (
        "(o: Opts) => {\n  sign(o.send);\n  return fetch(o.url, o.send);\n}",
        _INSIDE.format(url="o.url") + " and passes `o.send` to `sign`" + _MAY_CHANGE,
    ),
    "init-member-assigned-onto": (
        '(o: Opts) => {\n  Object.assign(o.send!, { method: "POST" });\n  return fetch(o.url, o.send);\n}',
        _INSIDE.format(url="o.url") + " and passes `o.send` to `Object.assign`" + _MAY_CHANGE,
    ),
    "init-member-alias-written": (
        '(o: Opts) => {\n  const init = o.send!;\n  init.method = "POST";\n  return fetch(o.url, o.send);\n}',
        _INSIDE.format(url="o.url") + " and assigns to a member of `init`" + _MAY_CHANGE,
    ),
    "init-member-of-a-rest-handed-on": (
        "(o: Opts) => {\n  const { url, ...rest } = o;\n  sign(rest.send);\n  return fetch(url, o.send);\n}",
        _INSIDE.format(url="url") + " and passes `rest.send` to `sign`" + _MAY_CHANGE,
    ),
    "init-member-by-its-key-written": (
        '(o: Opts) => {\n  o["send"]!.method = "PUT";\n  return fetch(o.url, o.send);\n}',
        _INSIDE.format(url="o.url") + " and assigns to a member of `o`" + _MAY_CHANGE,
    ),
    "copy-of-a-written-init-member": (
        ('(o: Opts) => {\n  const given = o.send!;\n  given.method = "PUT";\n  return fetch(o.url, { ...o.send });\n}'),
        _INSIDE.format(url="o.url") + " and assigns to a member of `given`" + _MAY_CHANGE,
    ),
    "also-xhr": (
        (
            '(o: Opts) => {\n  if (o.body) {\n    const x = new XMLHttpRequest();\n    x.open("POST", o.url);\n'
            "    return x.send(o.body);\n  }\n  return fetch(o.url);\n}"
        ),
        _INSIDE.format(url="o.url") + _SENT_TWICE,
    ),
    "also-beacon": (
        "({ url, body }: Opts) => (body ? navigator.sendBeacon(url, body) : fetch(url))",
        _INSIDE.format(url="url") + _SENT_TWICE,
    ),
    "also-jquery": (
        "(o: Opts) => (o.body ? $.post(o.url, o.body) : fetch(o.url))",
        _INSIDE.format(url="o.url") + _SENT_TWICE,
    ),
    "also-a-library": (
        "(o: Opts) => (o.body ? axios.put(o.url, o.body) : fetch(o.url))",
        _INSIDE.format(url="o.url") + _SENT_TWICE,
    ),
    "also-xhr-in-a-helper": (
        "(o: Opts) => (o.body ? upload(o.url) : fetch(o.url))",
        _INSIDE.format(url="o.url") + _SENT_TWICE,
    ),
    "also-xhr-beside-a-written-method": (
        (
            '(o: Opts) => {\n  if (o.body) {\n    const x = new XMLHttpRequest();\n    x.open("PUT", o.url);\n'
            '    return x.send(o.body);\n  }\n  return fetch(o.url, { method: "POST" });\n}'
        ),
        _INSIDE.format(url="o.url") + _SENT_TWICE,
    ),
    "also-beacon-beside-the-callers-method": (
        "(o: Opts) => (o.body ? navigator.sendBeacon(o.url, o.body) : fetch(o.url, { method: o.method }))",
        _INSIDE.format(url="o.url") + _SENT_TWICE,
    ),
}


@pytest.mark.parametrize(("helper", "why"), UNPROPOSED_OBJECT_URL_HELPERS.values(), ids=UNPROPOSED_OBJECT_URL_HELPERS)
def test_a_url_inside_an_object_that_no_options_client_reads_is_refused(
    propose_tree: Callable[..., route_map.FrontendScan], helper: str, why: str
) -> None:
    api = f"{_SENDERS}{_OPTS}declare const defaults: () => RequestInit;\ndeclare const normalize: (o: Opts) => void;\n"
    api += "declare const sign: (init?: RequestInit) => void;\n"
    scan = propose_tree({"lib/api.ts": f"{api}export const load = {helper};\n"})
    assert scan.wrappers == ()
    [refused] = scan.refused_wrappers
    assert refused.name == "load"
    assert refused.why.startswith(why), refused.why


def test_a_url_a_function_rewrites_makes_no_options_client(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    scan = propose_tree({"lib/api.ts": f"{_OPTS}export const load = (o: Opts) => fetch(`/api${{o.url}}`);\n"})
    assert (scan.wrappers, scan.refused_wrappers) == ((), ())


def test_a_method_of_a_class_that_takes_its_url_inside_an_object_is_refused(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    api = "export class Api {\n  load(o: { url: string }) {\n    return fetch(o.url);\n  }\n}\n"
    scan = propose_tree({"lib/api.ts": api})
    assert scan.wrappers == ()
    assert [r.why for r in scan.refused_wrappers] == [
        "takes its URL inside an object (`o.url`), which a call client does not express"
    ]


# A written `options` client reads the helper's own request as its own where the request hands the caller's on.
@pytest.mark.parametrize(
    "helper",
    [OBJECT_URL_HELPERS[name][0] for name in OBJECT_URL_HELPERS],
    ids=list(OBJECT_URL_HELPERS),
)
def test_an_options_client_as_proposed_reads_no_request_of_its_own(
    scan_tree: Callable[..., Scan], propose_tree: Callable[..., route_map.FrontendScan], helper: str
) -> None:
    tree = {"lib/api.ts": f"{_OPTS}export const load = {helper};\n"}
    [wrapper] = propose_tree(tree).wrappers
    spec = ClientSpec(
        kind="options",
        module="frontend/lib/api.ts",
        export="load",
        options_arg=wrapper.url_arg,
        url_property=wrapper.url_property,
        method_property=wrapper.method_property,
        default_method=wrapper.default_method,
    )
    scan = scan_tree({"tsconfig.json": TSCONFIG, **tree}, replace(PROPOSE_FRONTEND, clients=(FETCH_SPEC, spec)))
    assert [p.message for p in scan.problems if p.category is not None] == []
    assert scan.calls == []


_OPTIONS_CALLS = 'export const a = () => load({ url: "/a" });\nexport const b = () => load({ url: "/b", body: "1" });\n'
# A configured `options` client's request that may not send what its caller gave: (helper, method_property).
OWN_REQUEST_CHANGED = {
    "rest-reassigned": (
        (
            "({ url, body, ...init }: Opts & RequestInit) => {\n"
            '  if (body) init = { ...init, method: "POST" };\n  return fetch(url, init);\n}'
        ),
        "method",
    ),
    "rest-written": (
        (
            "({ url, ...init }: Opts & RequestInit) => {\n"
            '  if (init.body) init.method = "POST";\n  return fetch(url, init);\n}'
        ),
        "method",
    ),
    "rest-handed-on": (
        "({ url, ...init }: Opts & RequestInit) => {\n  sign(init);\n  return fetch(url, init);\n}",
        "method",
    ),
    "rest-without-the-method-written": (
        (
            "(o: Opts & RequestInit) => {\n  const { url, method, ...init } = o;\n"
            '  if (init.body) (init as RequestInit).method = "POST";\n  return fetch(url, init);\n}'
        ),
        None,
    ),
    "member-written": (
        '(o: Opts) => {\n  o.send!.method = "PUT";\n  return fetch(o.url, o.send);\n}',
        "send",
    ),
    "member-replaced": (
        '(o: Opts) => {\n  if (o.body) o.send = { method: "POST" };\n  return fetch(o.url, o.send);\n}',
        "send",
    ),
    "member-handed-on": (
        "(o: Opts) => {\n  sign(o.send);\n  return fetch(o.url, o.send);\n}",
        "send",
    ),
    "bound-member-written": (
        (
            "(o: Opts) => {\n  const { url, send = {} } = o;\n"
            '  if (o.body) send.method = "POST";\n  return fetch(url, send);\n}'
        ),
        "send",
    ),
    "bound-member-handed-on": (
        "({ url, send }: Opts) => {\n  sign(send);\n  return fetch(url, send);\n}",
        "send",
    ),
}


@pytest.mark.parametrize(("helper", "method_property"), OWN_REQUEST_CHANGED.values(), ids=OWN_REQUEST_CHANGED)
def test_a_request_that_may_change_what_an_options_client_was_handed_is_not_its_own(
    scan_tree: Callable[..., Scan], helper: str, method_property: str | None
) -> None:
    api = f"{_OPTS}declare const sign: (init?: RequestInit) => void;\nexport const load = {helper};\n"
    spec = ClientSpec(
        kind="options",
        module="frontend/lib/api.ts",
        export="load",
        options_arg=0,
        url_property="url",
        method_property=method_property,
    )
    tree = {"tsconfig.json": TSCONFIG, "lib/api.ts": api}
    scan = scan_tree(tree, replace(PROPOSE_FRONTEND, clients=(FETCH_SPEC, spec)))
    assert ["url_not_static" in p.message for p in scan.problems if p.category is not None] == [True]


# A second sender in an `options` client without `method_property`: (helper, default_method, the methods of
# `_OPTIONS_CALLS`, the second of which gives a `body`).
OPTIONS_SENDERS = {
    "xhr": (
        (
            '(o: Opts) => {\n  if (o.body) {\n    const x = new XMLHttpRequest();\n    x.open("POST", o.url);\n'
            "    return x.send(o.body);\n  }\n  return fetch(o.url);\n}"
        ),
        "GET",
        ["GET", "UNKNOWN"],
    ),
    "beacon-destructured": (
        "({ url, body }: Opts) => (body ? navigator.sendBeacon(url, body) : fetch(url))",
        "GET",
        ["GET", "UNKNOWN"],
    ),
    "jquery": ("(o: Opts) => (o.body ? $.post(o.url, o.body) : fetch(o.url))", "GET", ["GET", "UNKNOWN"]),
    "library": ("(o: Opts) => (o.body ? axios.put(o.url, o.body) : fetch(o.url))", "GET", ["GET", "UNKNOWN"]),
    "helper": ("(o: Opts) => (o.body ? upload(o.url) : fetch(o.url))", "GET", ["GET", "UNKNOWN"]),
    "unconditional": (
        "(o: Opts) => {\n  navigator.sendBeacon(o.url);\n  return fetch(o.url);\n}",
        "GET",
        ["UNKNOWN", "UNKNOWN"],
    ),
    "same-method": (
        '(o: Opts) => (o.body ? navigator.sendBeacon(o.url, o.body) : fetch(o.url, { method: "POST" }))',
        "POST",
        ["POST", "POST"],
    ),
    "another-url": (
        '(o: Opts) => {\n  navigator.sendBeacon("/log", o.url);\n  return fetch(o.url);\n}',
        "GET",
        ["GET", "GET"],
    ),
}


@pytest.mark.parametrize(("helper", "default", "methods"), OPTIONS_SENDERS.values(), ids=OPTIONS_SENDERS)
def test_a_second_sender_makes_an_options_clients_method_unknown(
    scan_tree: Callable[..., Scan], helper: str, default: str, methods: list[str]
) -> None:
    api = f"{_SENDERS}{_OPTS}export const load = {helper};\n{_OPTIONS_CALLS}"
    spec = ClientSpec(
        kind="options",
        module="frontend/lib/api.ts",
        export="load",
        options_arg=0,
        url_property="url",
        default_method=default,
    )
    tree = {"tsconfig.json": TSCONFIG, "lib/api.ts": api}
    scan = scan_tree(tree, replace(PROPOSE_FRONTEND, clients=(FETCH_SPEC, spec)))
    assert [c["method"] for c in scan.calls if c["client"] == "load"] == methods


def test_test_files_and_components_are_not_read_for_wrappers(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    tree = {
        "lib/api.test.ts": "export function testFetch(url: string) {\n  return fetch(url + '?t');\n}\n",
        "components/Panel.tsx": (
            "export function Panel({ url }: { url: string }) {\n  fetch(url);\n  return <div />;\n}\n"
        ),
        "lib/useData.ts": "export function useData(url: string) {\n  return fetch(url);\n}\n",
    }
    scan = propose_tree(tree)
    assert (scan.wrappers, scan.refused_wrappers) == ((), ())


def test_a_configured_wrapper_reports_its_other_calls_but_not_its_own_fetch(scan_tree: Callable[..., Scan]) -> None:
    frontend = replace(
        FRONTEND,
        clients=(
            FETCH_SPEC,
            ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1),
            ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiAll", url_arg=0, init_arg=1),
        ),
    )
    spread = "export const apiAll = (...args: [string, RequestInit?]) => apiFetch(...args);\n"
    scan = scan_tree({"tsconfig.json": TSCONFIG, "lib/api.ts": EXAMPLE_ONE + spread}, frontend)
    assert [p.message for p in scan.problems if p.category is not None] == []
    assert [(c["line"], c["client"], c["method"], render(c["urls"][0])) for c in scan.calls] == [
        (3, "fetch", "POST", "/auth/refresh"),
        (6, "apiFetch", "GET", "/me"),
        (7, "apiFetch", "PUT", "/me"),
        (8, "apiFetch", "GET", "/users/{param:id}"),
    ]


INIT_CHANGED = """\
export function assigned(url: string, init: RequestInit = {}) {
  Object.assign(init, { method: "POST" });
  return fetch(url, init);
}
function withPost(i: RequestInit) {
  i.method = "POST";
  return i;
}
export function helped(url: string, init: RequestInit = {}) {
  withPost(init);
  return fetch(url, init);
}
export function copied(url: string, init: RequestInit = {}) {
  const opts = { ...init };
  opts.method = "POST";
  return fetch(url, opts);
}
export function defaulted(url: string, init: RequestInit = { method: "POST" }) {
  return fetch(url, init);
}
export function fallback(url: string, init?: RequestInit) {
  return fetch(url, init ?? { method: "POST" });
}
function log(u: string, i: RequestInit) {
  i.method = "POST";
  return u;
}
export function logged(url: string, init: RequestInit = {}) {
  log(url, init);
  return fetch(url, init);
}
"""


def test_a_wrapper_that_may_change_the_method_of_its_init_is_refused(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    scan = propose_tree({"lib/api.ts": INIT_CHANGED})
    refused = {r.name: r.why for r in scan.refused_wrappers}
    assert refused == {
        "assigned": "passes `init` to `Object.assign`, so the method of its calls is not known",
        "helped": "passes `init` to `withPost`, so the method of its calls is not known",
        "copied": "assigns to a member of `opts`, so the method of its calls is not known",
        "defaulted": 'its init parameter\'s default `{ method: "POST" }` may set the method',
        "fallback": (
            'passes `init ?? { method: "POST" }` as the init of fetch, so the method of its calls is not known'
        ),
        "logged": "passes `init` to `log`, so the method of its calls is not known",
    }
    assert scan.wrappers == ()


def test_an_init_read_or_defaulted_to_an_empty_object_stays_the_callers(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    source = (
        "export function apiFetch(url: string, init?: RequestInit) {\n"
        "  const headers = new Headers(init?.headers);\n"
        "  const opts = { ...init, headers };\n"
        "  return fetch(url, opts);\n}\n"
        "export function apiOr(url: string, init?: RequestInit) {\n  return fetch(url, init ?? {});\n}\n"
        'export const a = () => apiFetch("/a");\nexport const b = () => apiOr("/b", { method: "POST" });\n'
    )
    wrappers = _wrappers(propose_tree({"lib/api.ts": source}))
    assert {name: (w.init_arg, w.default_method) for name, w in wrappers.items()} == {
        "apiFetch": (1, "GET"),
        "apiOr": (1, "GET"),
    }


def test_a_wrapper_that_calls_itself_or_a_cycle_is_refused_by_name(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    source = (
        "export async function retryGet(url: string, init?: RequestInit, n = 0): Promise<Response> {\n"
        "  const res = await fetch(url, init);\n"
        "  return res.ok || n > 2 ? res : retryGet(url, init, n + 1);\n}\n"
        "export async function ping(url: string, init?: RequestInit, n = 0): Promise<Response> {\n"
        "  return n > 2 ? fetch(url, init) : pong(url, init);\n}\n"
        "export async function pong(url: string, init?: RequestInit): Promise<Response> {\n"
        "  return ping(url, init, 1);\n}\n"
        'export const a = () => retryGet("/a");\nexport const b = () => ping("/b");\n'
    )
    scan = propose_tree({"lib/api.ts": source})
    assert {r.name: (r.line, r.why) for r in scan.refused_wrappers} == {
        "retryGet": (3, "calls itself with its URL parameter, so the calls that reach a client cannot be told"),
        "ping": (6, "passes its URL parameter on in a cycle through pong"),
    }
    assert scan.wrappers == ()


INSTANCE_OBJECT = """\
export const files = {
  get: (url: string) => fetch(url),
  upload: (file: File) => fetch(`/files/${file.name}`, { method: "POST", body: file }),
};
export const list = () => files.get("/files");
"""


def test_calls_inside_a_configured_client_other_than_its_own_request_are_reported(
    scan_tree: Callable[..., Scan],
) -> None:
    api = (
        "export async function apiFetch(url: string, init?: RequestInit): Promise<Response> {\n"
        '  void fetch(`/audit?u=${encodeURIComponent(url)}`, { method: "POST" });\n'
        "  const res = await fetch(url, init);\n"
        "  return res.ok ? res : fetch(`/v1${url}`);\n}\n"
        'export const getMe = () => apiFetch("/me");\n'
    )
    frontend = replace(
        FRONTEND,
        clients=(
            FETCH_SPEC,
            ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1),
            ClientSpec(kind="instance", module="frontend/lib/files.ts", export="files"),
        ),
    )
    scan = scan_tree({"tsconfig.json": TSCONFIG, "lib/api.ts": api, "lib/files.ts": INSTANCE_OBJECT}, frontend)
    assert sorted((c["file"], c["line"], c["client"], c["method"], render(c["urls"][0])) for c in scan.calls) == [
        ("frontend/lib/api.ts", 2, "fetch", "POST", "/audit?u={query:encodeURIComponent(url)}"),
        ("frontend/lib/api.ts", 6, "apiFetch", "GET", "/me"),
        ("frontend/lib/files.ts", 3, "fetch", "POST", "/files/{param:file.name}"),
        ("frontend/lib/files.ts", 5, "files", "GET", "/files"),
    ]
    # The fallback sends every caller's URL under `/v1`: as a row it would match every route there.
    assert [p.line for p in scan.kinds("unresolved_frontend_path") if "(url_behind_path)" in p.message] == [4]


def _resource(base: str, sub: str = "", after: str = "") -> str:
    subclass = f"class Items extends Resource {{ {sub} }}\n" if sub else ""
    return f'import {{ requestJson }} from "../lib/api";\nclass Resource {{ {base} }}\n{subclass}{after}\n'


_BASE_PATH = 'path() { return "/api/base"; } '
_SUB_PATH = 'path() { return "/api/sub"; }'
_SENDS_PATH = _BASE_PATH + "go() { return requestJson(this.path()); }"
_OVERRIDDEN: dict[str, tuple[str, list[tuple[str, str]]]] = {
    "whole-url": (_resource(_SENDS_PATH, _SUB_PATH), []),
    "element-access": (_resource(_BASE_PATH + 'go() { return requestJson(this["path"]()); }', _SUB_PATH), []),
    "this-by-another-name": (
        _resource(_BASE_PATH + "go() { const me = this; return requestJson(me.path()); }", _SUB_PATH),
        [],
    ),
    "prefix": (
        _resource(
            'root() { return "/api"; } go() { return requestJson(`${this.root()}/items`); }', 'root() { return "/v2"; }'
        ),
        [],
    ),
    "suffix": (
        _resource(
            'name() { return "base"; } go() { return requestJson(`/api/items/${this.name()}`); }',
            'name() { return "sub"; }',
        ),
        [("GET", "/api/items/{param:this.name()}")],
    ),
    "method": (
        _resource(
            'verb() { return "GET"; } go() { return requestJson("/api/items", { method: this.verb() }); }',
            'verb() { return "PUT"; }',
        ),
        [("UNKNOWN", "/api/items")],
    ),
    "static": (
        _resource(
            'static path() { return "/api/base"; } static go() { return requestJson(this.path()); }',
            'static path() { return "/api/sub"; }',
        ),
        [],
    ),
    "beside-an-unrelated-mixin-class": (
        _resource(
            _SENDS_PATH,
            after="type Ctor<T> = new (...a: any[]) => T;\n"
            "function Sized<T extends Ctor<{}>>(B: T) { return class extends B { size() { return 1; } }; }\n"
            'class Panel {}\nexport class Form extends Sized(Panel) { path() { return "/api/sub"; } }\n'
            "export const providers = [Resource];",
        ),
        [("GET", "/api/base")],
    ),
    "super": (
        _resource(_BASE_PATH, 'go() { return requestJson(super.path()); } path() { return "/api/sub"; }'),
        [("GET", "/api/base")],
    ),
    "no-subclass": (_resource(_SENDS_PATH), [("GET", "/api/base")]),
    "another-member-declared": (_resource(_SENDS_PATH, 'other() { return "/api/sub"; }'), [("GET", "/api/base")]),
    "static-beside-an-instance-method": (
        _resource(_SENDS_PATH, 'static path() { return "/api/sub"; }'),
        [("GET", "/api/base")],
    ),
    "bound-to-itself": (
        _resource(
            _BASE_PATH + "constructor() { this.path = this.path.bind(this); } go() { return requestJson(this.path()); }"
        ),
        [("GET", "/api/base")],
    ),
    "unrelated-class": (_resource(_SENDS_PATH, after=f"class Other {{ {_SUB_PATH} }}"), [("GET", "/api/base")]),
    "new-subclass": (_resource(_BASE_PATH, _SUB_PATH, "requestJson(new Items().path());"), [("GET", "/api/sub")]),
    "new-base": (_resource(_BASE_PATH, _SUB_PATH, "requestJson(new Resource().path());"), [("GET", "/api/base")]),
    "static-by-class-name": (
        _resource(
            'static path() { return "/api/base"; }',
            'static path() { return "/api/sub"; }',
            "requestJson(Resource.path());",
        ),
        [("GET", "/api/base")],
    ),
    "overridden-in-a-sibling": (
        _resource(_BASE_PATH, _SUB_PATH, "class Good extends Resource { go() { return requestJson(this.path()); } }"),
        [("GET", "/api/base")],
    ),
    "private": (
        _resource(
            '#path() { return "/api/base"; } go() { return requestJson(this.#path()); }',
            '#path() { return "/api/sub"; }',
        ),
        [("GET", "/api/base")],
    ),
    "called-from-a-class-between": (
        _resource(
            _BASE_PATH,
            after="class Mid extends Resource { go() { return requestJson(this.path()); } }\nclass Last extends Mid { "
            + _SUB_PATH
            + " }",
        ),
        [],
    ),
    "on-an-instance-beside-an-override": (
        _resource(
            _BASE_PATH, _SUB_PATH, "class Good extends Resource {}\nconst g = new Good();\nrequestJson(g.path());"
        ),
        [("GET", "/api/base")],
    ),
    "same-name-written-on-another-object": (
        _resource(
            _SENDS_PATH,
            after="interface Config { path?: string }\nexport function rewrite(c: Config, p: string) { c.path = p; return c; }",
        ),
        [("GET", "/api/base")],
    ),
}


@pytest.mark.parametrize(("source", "rows"), _OVERRIDDEN.values(), ids=_OVERRIDDEN)
def test_a_url_or_method_from_an_overridden_method_is_not_the_base_class_value(
    scan_tree: Callable[..., Scan], source: str, rows: list[tuple[str, str]]
) -> None:
    tree = {
        "lib/api.ts": "export function requestJson(url: string, init?: RequestInit) { return fetch(url, init); }\n",
        "src/use.ts": source,
    }
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="requestJson", url_arg=0, init_arg=1)
    scan = scan_tree(tree, replace(FRONTEND, tsconfig=None, clients=(client,)))
    assert [(c["method"], render(c["urls"][0])) for c in scan.calls] == rows
    unread = ["unresolved_http_method"] if ("UNKNOWN", "/api/items") in rows else []
    assert [p.kind for p in scan.problems] == (unread if rows else ["unresolved_frontend_path"])


_AB = (
    'export class A { path() { return "/api/a"; } verb() { return "GET"; } init() { return {}; } }\n'
    'export class B { path() { return "/api/b"; } verb() { return "PUT"; } init() { return { method: "PUT" }; } }\n'
)
_PLAIN = (
    'const a = { url: "/api/a", method: "GET", path: () => "/api/a" };\n'
    'const b = { url: "/api/b", method: "PUT", path() { return "/api/b"; } };\n'
)
_DERIVED = _AB + 'class C extends A { path() { return "/api/c"; } }\n'
_SHARED = 'class Base { path() { return "/api/base"; } }\nclass C extends Base {}\nclass D extends Base {}\n'


def _load(params: str, expr: str, before: str = _AB) -> str:
    return f"{before}export function load({params}) {{ return requestJson({expr}); }}\n"


_TABLE = (
    'const T = { a: { api: "/api/t", method: "POST", path: (id: string) => `/api/t/${id}` },\n'
    '  b: { api: "/api/t", method: "POST", path(id: string) { return `/api/t/${id}`; } } };\n'
)
_ALIKE = 'class E { path() { return "/api/same"; } }\nclass F { path() { return "/api/same"; } }\n'
_BY_KEY = "k: keyof typeof T"
# Read in every order, the entries lose the scan to its time limit.
_CALLS_BACK = "".join(f"  k{n}: {{ p: (k: string): string => T[k as keyof typeof T].p(k) }},\n" for n in range(12))
_UNKNOWN_URL: tuple[list[tuple[str, str]], list[str]] = ([], ["unresolved_frontend_path"])
_UNKNOWN_METHOD = ([("UNKNOWN", "/api/items")], ["unresolved_http_method"])


def _read(*paths: str) -> tuple[list[tuple[str, str]], list[str]]:
    return [("GET", path) for path in paths], []


_UNION: dict[str, tuple[str, tuple[list[tuple[str, str]], list[str]]]] = {
    "url-method": (_load("x: A | B", "x.path()"), _UNKNOWN_URL),
    "element-access": (_load("x: A | B", 'x["path"]()'), _UNKNOWN_URL),
    "optional-parameter": (_load("x?: A | B", "x?.path()"), _UNKNOWN_URL),
    "beside-null": (_load("x: A | B | null", "x!.path()"), _UNKNOWN_URL),
    "a-field": (
        _AB + "export class S { constructor(private api: A | B) {} go() { return requestJson(this.api.path()); } }\n",
        _UNKNOWN_URL,
    ),
    "either-instance": (
        _load("", "x.path()", _AB + "declare const c: boolean;\nconst x = c ? new A() : new B();\n"),
        _UNKNOWN_URL,
    ),
    # The checker types these as the base class alone.
    "a-class-or-its-subclass-instance": (
        _load("", "x.path()", _DERIVED + "declare const c: boolean;\nconst x = c ? new A() : new C();\n"),
        _UNKNOWN_URL,
    ),
    "a-nullish-default": (_load("x?: A", "(x ?? new C()).path()", _DERIVED), _UNKNOWN_URL),
    "a-member-holding-either": (
        _load("", "s.api.path()", _AB + "declare const c: boolean;\nconst s = { api: c ? new A() : new B() };\n"),
        _UNKNOWN_URL,
    ),
    "a-class-or-an-interface": (
        _load("x: A | Named", "x.path()", _AB + "interface Named { path(): string }\n"),
        _UNKNOWN_URL,
    ),
    "object-literals": (_load("x: typeof a | typeof b", "x.path()", _PLAIN), _UNKNOWN_URL),
    "a-property": (_load("x: typeof a | typeof b", "x.url", _PLAIN), _UNKNOWN_URL),
    "getters": (
        _load(
            "x: A | B",
            "x.url",
            'class A { get url() { return "/api/a"; } }\nclass B { get url() { return "/api/b"; } }\n',
        ),
        _UNKNOWN_URL,
    ),
    "static-methods": (
        _load(
            "K: typeof A | typeof B",
            "K.path()",
            'class A { static path() { return "/api/a"; } }\nclass B { static path() { return "/api/b"; } }\n',
        ),
        _UNKNOWN_URL,
    ),
    "a-class-or-its-subclass": (_load("x: A | C", "x.path()", _DERIVED), _UNKNOWN_URL),
    "http-method": (_load("x: A | B", '"/api/items", { method: x.verb() }'), _UNKNOWN_METHOD),
    "http-method-property": (
        _load("x: typeof a | typeof b", '"/api/items", { method: x.method }', _PLAIN),
        _UNKNOWN_METHOD,
    ),
    "an-init-a-method-gives": (_load("x: A | B", '"/api/items", { ...x.init() }'), _UNKNOWN_METHOD),
    "null-beside-one": (_load("x: A | null", "x!.path()"), _read("/api/a")),
    "optional-one": (_load("x?: A", "x?.path()"), _read("/api/a")),
    "inherited-by-both": (_load("x: C | D", "x.path()", _SHARED), _read("/api/base")),
    "inherited-instances": (
        _load("", "x.path()", _SHARED + "declare const c: boolean;\nconst x = c ? new C() : new D();\n"),
        _read("/api/base"),
    ),
    "a-subclass-that-declares-none": (
        _load("x: A | C", "x.path()", _AB + "class C extends A {}\n"),
        _read("/api/a"),
    ),
    "one-generic-class": (
        _load("x: G<string> | G<number>", "x.path()", 'class G<T> { path() { return "/api/g"; } }\n'),
        _read("/api/g"),
    ),
    "a-class-merged-with-an-interface": (
        _load("x: M", "x.path()", 'interface M { path(): string }\nclass M { path() { return "/api/m"; } }\n'),
        _read("/api/m"),
    ),
    "narrowed": (
        _AB + "export function load(x: A | B) { if (x instanceof A) return requestJson(x.path()); return null; }\n",
        _read("/api/a"),
    ),
    "one-of-two-literals": (
        _load("", "x.url", _PLAIN + "declare const c: boolean;\nconst x = c ? a : b;\n"),
        _read("/api/a", "/api/b"),
    ),
    "a-table-of-one-method": (
        _load(_BY_KEY, '"/api/items", { method: T[k].method }', _TABLE),
        ([("POST", "/api/items")], []),
    ),
    "a-table-of-one-url": (_load(_BY_KEY, "T[k].api", _TABLE), _read("/api/t")),
    "a-table-of-one-template": (_load(_BY_KEY, 'T[k].path("1")', _TABLE), _read("/api/t/1")),
    "a-const-table-of-one-url": (
        _load(_BY_KEY, "T[k].api", 'const T = { a: { api: "/api/t" }, b: { api: "/api/t" } } as const;\n'),
        _read("/api/t"),
    ),
    "classes-that-give-one-url": (_load("x: E | F", "x.path()", _ALIKE), _read("/api/same")),
    "a-table-of-two-methods": (
        _load(
            _BY_KEY,
            '"/api/items", { method: T[k].method }',
            'const T = { a: { method: "POST" }, b: { method: "PUT" } };\n',
        ),
        _UNKNOWN_METHOD,
    ),
    "a-table-of-two-templates": (
        _load(_BY_KEY, "T[k].path()", 'const T = { a: { path: () => "/api/a" }, b: { path: () => "/api/b" } };\n'),
        _UNKNOWN_URL,
    ),
    "a-written-method": (
        _load(_BY_KEY, '"/api/items", { method: T[k].method }', _TABLE + 'T.b.method = "PUT";\n'),
        _UNKNOWN_METHOD,
    ),
    "a-written-url": (_load(_BY_KEY, "T[k].api", _TABLE + 'T.b.api = "/api/w";\n'), _UNKNOWN_URL),
    "a-written-function": (
        _load(_BY_KEY, 'T[k].path("1")', _TABLE + 'T.b.path = () => "/api/w";\n'),
        _UNKNOWN_URL,
    ),
    "entries-that-call-back-into-their-table": (
        _load(_BY_KEY, "T[k].p(k)", f"const T = {{\n{_CALLS_BACK}}};\n"),
        _UNKNOWN_URL,
    ),
    "a-namespace-member": (
        'import * as barrel from "../lib/barrel";\n' + _load("", "`/api/x?${barrel.urls}`", ""),
        _read("/api/x?{query:barrel.urls}"),
    ),
}


@pytest.mark.parametrize(("source", "answer"), _UNION.values(), ids=_UNION)
def test_a_member_that_several_classes_of_a_union_declare_is_read_only_where_all_agree(
    scan_tree: Callable[..., Scan], source: str, answer: tuple[list[tuple[str, str]], list[str]]
) -> None:
    rows, kinds = answer
    tree = {
        "lib/api.ts": "export function requestJson(url: string, init?: RequestInit) { return fetch(url, init); }\n",
        "lib/urls.ts": 'export const users = "/users";\n',
        "lib/barrel.ts": 'export * as urls from "./urls";\n',
        "src/use.ts": f'import {{ requestJson }} from "../lib/api";\n{source}',
    }
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="requestJson", url_arg=0, init_arg=1)
    scan = scan_tree(tree, replace(FRONTEND, tsconfig=None, clients=(client,)))
    assert [(c["method"], render(url)) for c in scan.calls for url in c["urls"]] == rows
    line = next(n for n, text in enumerate(tree["src/use.ts"].splitlines(), 1) if "requestJson(" in text)
    assert [(p.kind, p.line) for p in scan.problems] == [(kind, line) for kind in kinds]


_DYNAMICALLY_IMPORTED = {
    "destructured": 'async function f() { const { default: axios } = await import("axios"); return axios.get("/api/items"); }',
    "written-in-place": 'async function f() { return (await import("axios")).default.get("/api/items"); }',
    "held": 'async function f() { const ax = (await import("axios")).default; return ax.get("/api/items"); }',
    "then-namespace": 'export const f = () => import("axios").then((m) => m.default.get("/api/items"));',
    "then-destructured": 'export const f = () => import("axios").then(({ default: ax }) => ax.get("/api/items"));',
    "namespace-held": 'async function f() { const m = await import("axios"); return m.get("/api/items"); }',
    "namespace-in-place": 'async function f() { return (await import("axios")).get("/api/items"); }',
}


@pytest.mark.parametrize(
    ("package", "source"),
    [("axios", source) for source in _DYNAMICALLY_IMPORTED.values()]
    + [("ky", 'async function f() { const { default: ky } = await import("ky"); return ky.get("/api/items"); }')],
    ids=[*_DYNAMICALLY_IMPORTED, "ky"],
)
def test_a_call_on_a_package_loaded_with_import_is_listed(
    scan_tree: Callable[..., Scan], package: str, source: str
) -> None:
    tree = {"app/use.js": f"{source}\n", "package.json": f'{{"dependencies":{{"{package}":"1"}}}}\n'}
    client = ClientSpec(kind="instance", package=package, export="default")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(client,)))
    assert [(c["method"], render(c["urls"][0])) for c in scan.calls] == [("GET", "/api/items")]


_IMPORTED_HOUSE_CLIENT = {
    "namespace-default": ('const m = await import("@acme/api"); return m.default.get("/items");', True),
    "written-in-place-default": ('return (await import("@acme/api")).default.get("/items");', True),
    "then-default": ('return import("@acme/api").then((m) => m.default.get("/items"));', True),
    "namespace": ('const m = await import("@acme/api"); return m.get("/items");', False),
    "written-in-place": ('return (await import("@acme/api")).get("/items");', False),
    "named-export": ('const { get } = await import("@acme/api"); return get("/items");', False),
    "then-namespace": ('return import("@acme/api").then((m) => m.get("/items"));', False),
}


@pytest.mark.parametrize(("body", "read"), _IMPORTED_HOUSE_CLIENT.values(), ids=_IMPORTED_HOUSE_CLIENT)
def test_an_imported_namespace_of_another_package_is_not_its_default_client(
    scan_tree: Callable[..., Scan], body: str, read: bool
) -> None:
    tree = {
        "app/use.js": f"export async function f() {{ {body} }}\n",
        "package.json": '{"dependencies":{"@acme/api":"1"}}\n',
    }
    client = ClientSpec(kind="instance", package="@acme/api", export="default", base_path="/api")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(client,)))
    assert [(c["method"], render(c["urls"][0])) for c in scan.calls] == ([("GET", "/api/items")] if read else [])
    assert not scan.problems


@pytest.mark.parametrize(
    "body",
    [
        'const { ...api } = await import("@acme/api"); return api.get("/items");',
        'return import("@acme/api").then(({ ...api }) => api.get("/items"));',
        'const { ...api } = require("@acme/api"); return api.get("/items");',
    ],
    ids=["awaited", "in-then", "required"],
)
def test_the_rest_of_a_module_is_not_the_export_of_its_name(scan_tree: Callable[..., Scan], body: str) -> None:
    tree = {
        "app/use.js": f"export async function f() {{ {body} }}\n",
        "package.json": '{"dependencies":{"@acme/api":"1"}}\n',
    }
    client = ClientSpec(kind="instance", package="@acme/api", export="api", base_path="/api")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(client,)))
    assert not scan.calls


def test_a_method_taken_from_an_imported_default_is_reported(scan_tree: Callable[..., Scan]) -> None:
    source = (
        'export async function f() { const { get } = (await import("axios")).default; return get("/api/items"); }\n'
    )
    tree = {"app/use.js": source, "package.json": '{"dependencies":{"axios":"1"}}\n'}
    scan = scan_tree(
        tree, replace(JS_FRONTEND, clients=(ClientSpec(kind="instance", package="axios", export="default"),))
    )
    assert not scan.calls
    assert ["client_reference_not_called" in p.message for p in scan.problems] == [True]


_UNNAMED_KEY = {
    "of-the-namespace": 'const { ["get"]: send } = await import("axios"); return send("/api/items");',
    "of-the-default": 'const { ["get"]: send } = (await import("axios")).default; return send("/api/items");',
    "in-then": 'return import("axios").then(({ ["get"]: send }) => send("/api/items"));',
    "numeric": 'const { 0: send } = await import("axios"); return send("/api/items");',
}


@pytest.mark.parametrize("body", _UNNAMED_KEY.values(), ids=_UNNAMED_KEY)
def test_a_member_taken_by_a_computed_key_is_not_the_imported_client(scan_tree: Callable[..., Scan], body: str) -> None:
    tree = {
        "app/use.js": f"export async function f() {{ {body} }}\n",
        "package.json": '{"dependencies":{"axios":"1"}}\n',
    }
    client = ClientSpec(kind="instance", package="axios", export="default")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(client,)))
    assert not scan.calls


_HELD_INITS = {
    "handed-the-holder": (
        "const request = { options: { ...init } }; sign(request); return fetch(url, request.options);",
        "UNKNOWN",
    ),
    "written-in-place": (
        'const req = { init: { ...init } }; req.init.method = "PUT"; return fetch(url, req.init);',
        "UNKNOWN",
    ),
    "read-by-a-pattern": (
        'const req = { init: { ...init } }; req.init.method = "PUT"; const { init: o } = req; return fetch(url, o);',
        "UNKNOWN",
    ),
    "through-a-const": (
        'const req = { init: { ...init } }; const o = req.init; o.method = "PUT"; return fetch(url, o);',
        "UNKNOWN",
    ),
    "nested": ('const req = { a: { b: { ...init } } }; req.a.b.method = "PUT"; return fetch(url, req.a.b);', "UNKNOWN"),
    "in-an-array": ('const list = [{ ...init }]; list[0].method = "PUT"; return fetch(url, list[0]);', "UNKNOWN"),
    "no-copy": ("const req = { init }; force(req); return fetch(url, req.init);", "UNKNOWN"),
    "only-read": ("const req = { init: { ...init } }; return fetch(url, req.init);", "GET"),
    "another-member-written": (
        'const req = { init: { ...init }, other: {} as any }; req.other.method = "PUT"; return fetch(url, req.init);',
        "GET",
    ),
    "handed-and-only-read": ("const req = { init }; log(req); return fetch(url, req.init);", "GET"),
    "behind-a-cast": (
        'const req = ({ init: { ...init } }) as any; req.init.method = "PUT"; return fetch(url, req.init);',
        "UNKNOWN",
    ),
    "built-by-a-helper": ("const r = build(init); return fetch(url, r.init);", "GET"),
    "a-member-given-the-init-later": (
        "const ref = { current: {} as RequestInit }; ref.current = init; return fetch(url, ref.current);",
        "GET",
    ),
    "defaults-configured-elsewhere": (
        "const { defaults } = cfg; return fetch(url, { ...defaults, ...init });",
        "UNKNOWN",
    ),
    "sent-by-a-helper": (
        'const req = { init: { ...init } }; req.init.method = "PUT"; return send(url, req.init);',
        "UNKNOWN",
    ),
    "with-a-transformed-url": (
        'const req = { init: { ...init } }; req.init.method = "PUT"; return fetch(url.replace("a", "b"), req.init);',
        "UNKNOWN",
    ),
    "only-read-and-transformed": (
        'const req = { init: { ...init } }; return fetch(url.replace("a", "b"), req.init);',
        "GET",
    ),
}


@pytest.mark.parametrize(("body", "method"), _HELD_INITS.values(), ids=_HELD_INITS)
def test_a_write_to_an_init_the_client_holds_in_an_object_is_seen(
    scan_tree: Callable[..., Scan], body: str, method: str
) -> None:
    api = (
        f"export function requestJson(url: string, init: RequestInit = {{}}) {{ {body} }}\n"
        'function sign(request: any) { request.options.method = "PUT"; }\n'
        'function force(r: any) { r.init.method = "PUT"; }\n'
        "function log(x: any) { console.log(x.init); }\n"
        'function build(o: RequestInit) { return { init: { ...o, credentials: "include" as const } }; }\n'
        "const cfg = { defaults: {} as RequestInit };\n"
        "function send(u: string, i: RequestInit) { return fetch(`/v1${u}`, i); }\n"
        "export function configure(d: RequestInit) { cfg.defaults = d; }\n"
        "export function post(url: string, init: RequestInit = {}) {\n"
        '  const c = build(init); c.init.method = "POST"; return fetch(url, c.init);\n}\n'
    )
    tree = {"lib/api.ts": api, "src/use.ts": 'import { requestJson } from "../lib/api";\nrequestJson("/api/items");\n'}
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="requestJson", url_arg=0, init_arg=1)
    scan = scan_tree(tree, replace(FRONTEND, tsconfig=None, clients=(client,)))
    assert [c["method"] for c in scan.calls] == [method]


_PREFIX_WHERE_MISSING = (
    'const base = process.env.NEXT_PUBLIC_BASE ?? "";\n'
    'function apiPath(path: string) { return path.startsWith("/api") ? path : `/api${path}`; }\n'
)


@pytest.mark.parametrize(
    ("url", "reported"),
    [("`${base}${apiPath(path)}`", []), ("apiPath(path)", []), ("`${base}/api${path}`", [])],
    ids=["behind-a-base-and-prefix-where-missing", "prefix-where-missing", "behind-a-base"],
)
def test_a_clients_own_request_never_matches_every_route_under_its_prefix(
    scan_tree: Callable[..., Scan], url: str, reported: list[int]
) -> None:
    api = f"{_PREFIX_WHERE_MISSING}export function apiFetch(path: string, init?: RequestInit) {{ return fetch({url}, init); }}\n"
    use = 'import { apiFetch } from "./api";\nexport const a = () => apiFetch("/items");\n'
    client = ClientSpec(
        kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1, base_path="/api"
    )
    frontend = replace(FRONTEND, clients=(FETCH_SPEC, client))
    scan = scan_tree({"tsconfig.json": TSCONFIG, "lib/api.ts": api, "lib/use.ts": use}, frontend)
    assert [(c["file"], render(c["urls"][0])) for c in scan.calls] == [("frontend/lib/use.ts", "/api/items")]
    assert [p.line for p in scan.kinds("unresolved_frontend_path")] == reported


def test_a_function_of_another_classic_script_is_not_the_configured_client(scan_tree: Callable[..., Scan]) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/one.js", export="api", url_arg=0, init_arg=1)
    tree = {
        "lib/one.js": 'async function api(path) {\n  return fetch(path);\n}\napi("/a/items");\n',
        "lib/two.js": 'async function api(path) {\n  return fetch("/kiln/" + path);\n}\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert ("frontend/lib/two.js", "/kiln/{param:path}") in [(c["file"], render(c["urls"][0])) for c in scan.calls]


def test_each_of_two_scripts_clients_of_one_name_keeps_its_own_send_to_itself(scan_tree: Callable[..., Scan]) -> None:
    clients = tuple(
        ClientSpec(kind="call", module=f"frontend/lib/{name}.js", export="api", url_arg=0, init_arg=1, base_path="")
        for name in ("one", "two")
    )
    script = 'async function api(path, init) {{\n  return fetch("/v1" + path, init);\n}}\napi("/{}/items");\n'
    tree = {f"lib/{name}.js": script.format(name) for name in ("one", "two")}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, *clients)))
    assert [c for c in scan.calls if c["line"] == 2] == []


# A client's own `fetch` of its URL behind a path: what stands before its function, and the function's body.
_OWN_URL_BEHIND_A_PATH = {
    "behind-the-environment": ("", "return fetch(`${process.env.API_URL}${path}`, init);"),
    "behind-a-const": ("", 'const url = `${process.env.API_URL ?? ""}${path}`;\n  return fetch(url, init);'),
    "behind-a-path": ("", "return fetch(`/api${path}`, init);"),
    "behind-a-base-and-a-path": ("", "return fetch(`${process.env.API_URL}/api${path}`, init);"),
    "prefix-where-missing": (_PREFIX_WHERE_MISSING, "return fetch(`${base}${apiPath(path)}`, init);"),
}


# `base_path = ""` says the backend gets the URL as the client is given it.
@pytest.mark.parametrize("base_path", ["", None], ids=["declared-as-given", "no-base-path"])
@pytest.mark.parametrize(("before", "body"), _OWN_URL_BEHIND_A_PATH.values(), ids=_OWN_URL_BEHIND_A_PATH)
def test_a_clients_own_send_is_no_call_whatever_stands_before_the_url(
    scan_tree: Callable[..., Scan], before: str, body: str, base_path: str | None
) -> None:
    api = f"{before}export function apiFetch(path: string, init?: RequestInit) {{ {body} }}\n"
    use = 'import { apiFetch } from "./api";\nexport const a = () => apiFetch("/api/items");\n'
    client = ClientSpec(
        kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1, base_path=base_path
    )
    frontend = replace(FRONTEND, clients=(FETCH_SPEC, client))
    scan = scan_tree({"tsconfig.json": TSCONFIG, "lib/api.ts": api, "lib/use.ts": use}, frontend)
    assert [(c["file"], render(c["urls"][0])) for c in scan.calls] == [("frontend/lib/use.ts", "/api/items")]
    if base_path == "":
        assert [p.message for p in scan.problems if p.is_diagnostic] == []


# Under `base_path = ""`: the body of a client whose send behind a path is not all it may do with its URL.
_NOT_THE_ONLY_SEND = {
    "one-fetch-two-urls": "return fetch(process.env.MOCK ? `/api/mock${path}` : path, init);",
    "beside-a-sender-nobody-reads": "sdk.send(path, init);\n  return fetch(`/api/legacy${path}`, init);",
    "beside-the-request-as-given": "fetch(path, init);\n  return fetch(`/api/legacy${path}`, init);",
    "with-its-own-method": 'return fetch(`/api${path}`, { method: "HEAD" });',
    "behind-a-base-that-falls-back-to-a-path": 'return fetch(`${process.env.API_URL || "/api"}${path}`, init);',
}


@pytest.mark.parametrize("body", _NOT_THE_ONLY_SEND.values(), ids=_NOT_THE_ONLY_SEND)
def test_a_send_behind_a_path_that_is_not_proven_the_only_one_is_said(
    scan_tree: Callable[..., Scan], body: str
) -> None:
    api = f"declare const sdk: any;\nexport function apiFetch(path: string, init?: RequestInit) {{ {body} }}\n"
    client = ClientSpec(
        kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1, base_path=""
    )
    scan = scan_tree({"tsconfig.json": TSCONFIG, "lib/api.ts": api}, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    assert ["(url_behind_path)" in p.message for p in scan.kinds("unresolved_frontend_path")] == [True]


@pytest.mark.parametrize(
    ("send", "path"),
    [
        ("fetch(`/api/audit?next=${path}`)", "/api/audit"),
        ("fetch(`/api/users/${path}/seen`)", "/api/users/{param:path}/seen"),
        ("fetch(path).then((r) => r.json()).then(({ id }) => fetch(`/api/users/${id}`))", "/api/users/{param:id}"),
    ],
    ids=["in-a-query", "before-a-path", "a-value-of-the-answer"],
)
@pytest.mark.parametrize("base_path", ["", None], ids=["declared-as-given", "no-base-path"])
def test_a_request_of_its_own_inside_a_client_stays_a_call(
    scan_tree: Callable[..., Scan], send: str, path: str, base_path: str | None
) -> None:
    api = f"export function apiFetch(path: string) {{ return {send}; }}\n"
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, base_path=base_path)
    scan = scan_tree({"tsconfig.json": TSCONFIG, "lib/api.ts": api}, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    assert [render(c["urls"][0]).partition("?")[0] for c in scan.calls] == [path]


_API_PATH = 'function apiPath(p: string) { return p.startsWith("/api") ? p : `/api${p}`; }\n'
_SEND = "function send(u: string, i?: RequestInit) { return fetch(u, i); }\n"

# What stands before the client, and its body: every request adds the `base_path` only where the URL lacks it. With no
# body, the first is the whole module.
_PREFIXED_ONCE = {
    "ternary": ("", 'return fetch(path.startsWith("/api") ? path : `/api${path}`, init);'),
    "negated": ("", 'return fetch(!path.startsWith("/api") ? `/api${path}` : path, init);'),
    "constant-prefix": ('const API = "/api";\n', "return fetch(path.startsWith(API) ? path : API + path, init);"),
    "constant-url": ("", 'const url = path.startsWith("/api") ? path : `/api${path}`;\n  return fetch(url, init);'),
    "helper": (_API_PATH, "return fetch(apiPath(path), init);"),
    "arrow-helper-behind-a-base": (
        'const base = process.env.BASE ?? "";\nconst apiPath = (p: string) => (p.startsWith("/api") ? p : "/api" + p);\n',
        "return fetch(`${base}${apiPath(path)}`, init);",
    ),
    "query-after": (_API_PATH, "return fetch(`${apiPath(path)}?v=1`, init);"),
    "query-assigned": (_API_PATH, 'path += "?v=1";\n  return fetch(apiPath(path), init);'),
    "query-joined-to-the-result": (_API_PATH, 'return fetch(apiPath(path) + "?m=" + init?.method, init);'),
    "query-joined-to-a-template": (_API_PATH, "return fetch(`${apiPath(path)}?m=` + init?.method, init);"),
    "sent-by-a-helper": (_API_PATH + _SEND, "return send(apiPath(path), init);"),
    "tested-by-the-helper-that-sends": (
        _API_PATH + "function send(u: string, i?: RequestInit) { return fetch(apiPath(u), i); }\n",
        "return send(path, init);",
    ),
    "two-requests": (_API_PATH, "return fetch(apiPath(path), init).catch(() => fetch(apiPath(path), init));"),
    "calls-itself": (_API_PATH, "return fetch(apiPath(path), init).catch(() => apiFetch(path, init));"),
    "another-read-only-method-in-a-condition": (
        _API_PATH,
        'const sep = path.includes("?") ? "&" : "?";\n  return fetch(`${apiPath(path)}${sep}v=1`, init);',
    ),
    "logs-the-url": (
        _API_PATH,
        "console.log(path);\n  console.log(`GET ${path}`);\n  console.log({ path });\n  return fetch(apiPath(path), init);",
    ),
    "a-return-per-branch": (
        'function apiPath(p: string) { if (p.startsWith("/api")) return p; return `/api${p}`; }\n',
        "return fetch(apiPath(path), init);",
    ),
    "negated-returns-in-braces": (
        'function apiPath(p: string) { if (!p.startsWith("/api")) { return `/api${p}`; } return p; }\n',
        "return fetch(apiPath(path), init);",
    ),
    "returns-with-an-else": (
        'function apiPath(p: string) { if (p.startsWith("/api")) { return p; } else { return "/api" + p; } }\n',
        "return fetch(apiPath(path), init);",
    ),
}
_PREFIXED_ONCE |= {
    "made-by-a-maker": (
        (
            f"{_API_PATH}function make() {{ return (p: string, i?: RequestInit) => fetch(apiPath(p), i); }}\n"
            "export const apiFetch = make();\n"
        ),
        "",
    ),
    "thrown-in-an-error": (
        _API_PATH,
        "if (!init) throw new Error(`GET ${path}`);\n  return fetch(apiPath(path), init);",
    ),
    "named-in-an-error": (
        _API_PATH,
        "if (!init) throw Error(apiPath(path));\n  return fetch(apiPath(path), init);",
    ),
}
_OFETCH = 'import { ofetch } from "ofetch";\n' + _API_PATH
_AXIOS = 'import axios from "axios";\n' + _API_PATH
_PREFIXED_ALWAYS = {
    "given-to-a-wrapper": (
        (
            f"{_API_PATH}function wrap(f: any) {{ return async (p: string, i?: any) => f(`/api${{p}}`, i); }}\n"
            "export const apiFetch = wrap(async (path: string, init?: any) => fetch(apiPath(path), init));\n"
        ),
        "",
    ),
    "a-base-url-option": (_AXIOS, 'return axios.get(apiPath(path), { baseURL: "/api" });'),
    "a-base-url-option-on-an-instance": (
        _AXIOS + "const http = axios.create();\n",
        'return http.post(apiPath(path), init?.body, { baseURL: "/api" });',
    ),
    "a-base-url-option-held-and-spread": (
        _AXIOS + 'const options = { baseURL: "/api" };\n',
        "return axios.get(apiPath(path), { ...options });",
    ),
    "a-base-url-option-by-a-computed-name": (_AXIOS, 'return axios.get(apiPath(path), { ["baseURL"]: "/api" });'),
    "a-prefix-url-option": (_AXIOS, 'return axios.get(apiPath(path), { prefixUrl: "/api" });'),
    "a-base-url-option-for-a-helper": (
        _AXIOS + "function send(u: string, o?: object) { return axios.get(u, o); }\n",
        'return send(apiPath(path), { baseURL: "/api" });',
    ),
    "a-query-appended-in-a-request": (
        _OFETCH,
        'if (init?.signal) return ofetch("/api" + (path += "?v=1"));\n  return fetch(apiPath(path), init);',
    ),
    "a-query-appended-as-an-argument": (
        _OFETCH,
        'if (init?.signal) return ofetch((path += "?v=1"));\n  return fetch(apiPath(path), init);',
    ),
    "a-query-appended-in-a-const": (
        _OFETCH,
        (
            'const full = (path += "?v=1");\n  if (init?.signal) return ofetch(`/api${full}`);\n'
            "  return fetch(apiPath(path), init);"
        ),
    ),
    "thrown-in-the-programs-own-error": (
        _OFETCH + "class Error { constructor(m: string) { ofetch(m); } }\n",
        "if (!init) throw new Error(`/api${path}`);\n  return fetch(apiPath(path), init);",
    ),
    "held-in-an-array": (
        _OFETCH,
        "const all = [`/api${path}`];\n  if (init?.signal) return ofetch(all);\n  return fetch(apiPath(path), init);",
    ),
    "held-under-another-key": (
        _OFETCH,
        "if (init?.signal) return ofetch({ target: `/api${path}` });\n  return fetch(apiPath(path), init);",
    ),
    "read-from-an-object": (
        _OFETCH,
        (
            "const cfg = { full: `/api${path}` };\n  if (init?.signal) return ofetch(cfg.full);\n"
            "  return fetch(apiPath(path), init);"
        ),
    ),
    "read-through-arguments": (
        _OFETCH,
        "return fetch(apiPath(path), init).catch(() => ofetch(arguments[0]));",
    ),
    "handed-to-a-constructor": (_API_PATH, "return fetch(new URL(apiPath(path), location.origin), init);"),
    "as-given-in-a-const": (
        'function apiPath(p: string) { const q = p; if (q.startsWith("/api")) return q; return `/api${q}`; }\n',
        "return fetch(apiPath(path), init);",
    ),
    "a-second-const": (_API_PATH, "const url = apiPath(path);\n  const again = url;\n  return fetch(again, init);"),
    "the-prefixed-url-stored": (
        _API_PATH,
        "const options = { url: apiPath(path) };\n  return fetch(options.url, init);",
    ),
    "another-string": ("", 'return fetch(location.pathname.startsWith("/api") ? path : `/api${path}`, init);'),
    "another-prefix": ("", 'return fetch(path.startsWith("/apis") ? path : `/api${path}`, init);'),
    "two-slashes-after-the-prefix": ("", 'return fetch(path.startsWith("/api//") ? path : `/api${path}`, init);'),
    "less-than-the-prefix": ("", 'return fetch(path.startsWith("/ap") ? path : `/api${path}`, init);'),
    "both-tests": (
        "",
        (
            'if (init?.signal) return fetch(path.startsWith("/api") ? path : `/api${path}`, init);\n'
            '  return fetch(path.startsWith("/api/") ? path : `/api${path}`, init);'
        ),
    ),
    "another-test": ("", 'return fetch(path.includes("/api") ? path : `/api${path}`, init);'),
    "from-a-position": ("", 'return fetch(path.startsWith("/api", 1) ? path : `/api${path}`, init);'),
    "branches-swapped": ("", 'return fetch(path.startsWith("/api") ? `/api${path}` : path, init);'),
    "another-choice": ("", "return fetch(init ? path : `/api${path}`, init);"),
    "one-of-two-requests": (
        _API_PATH,
        "return fetch(apiPath(path), init).catch(() => fetch(`/api${path}`, init));",
    ),
    "also-sent-as-given": (_API_PATH, "return fetch(apiPath(path), init).catch(() => fetch(path, init));"),
    "reassigned": (_API_PATH, "path = path.trim();\n  return fetch(apiPath(path), init);"),
    "prefixed-by-a-reassignment": (
        "",
        'if (!path.startsWith("/api")) path = `/api${path}`;\n  return fetch(path, init);',
    ),
    "reassigned-in-the-helper": (
        'function apiPath(p: string) { p = p.trim(); return p.startsWith("/api") ? p : `/api${p}`; }\n',
        "return fetch(apiPath(path), init);",
    ),
    "built-for-an-unread-sender": (
        _API_PATH + "const send = withAuth(fetch);\n",
        "send(`/api${path}`);\n  return fetch(apiPath(path), init);",
    ),
    "built-for-a-helper": (_API_PATH + _SEND, "send(`/api${path}`);\n  return fetch(apiPath(path), init);"),
    "xhr": (
        _API_PATH,
        'new XMLHttpRequest().open("GET", `/api${path}`);\n  return fetch(apiPath(path), init);',
    ),
    "behind-a-path": (_API_PATH, "return fetch(`/v1${apiPath(path)}`, init);"),
    "instance-with-a-base": (
        'import axios from "axios";\nconst http = axios.create({ baseURL: "/api" });\n' + _API_PATH,
        "return http.get(apiPath(path));",
    ),
    "built-for-a-constructor": (
        _API_PATH,
        "if (init?.signal) return new EventSource(`/api${path}`);\n  return fetch(apiPath(path), init);",
    ),
    "held-for-an-unread-sender": (
        'import { ofetch } from "ofetch";\n' + _API_PATH,
        (
            'let full = path;\n  if (!path.startsWith("http")) full = `/api${path}`;\n'
            "  if (init?.signal) return ofetch(full, init);\n  return fetch(apiPath(path), init);"
        ),
    ),
    "held-in-an-object-for-an-unread-sender": (
        'import { ofetch } from "ofetch";\n' + _API_PATH,
        "let full = `/api${path}`;\n  if (init?.signal) return ofetch({ url: full });\n  return fetch(apiPath(path), init);",
    ),
    "held-for-a-constructor": (
        _API_PATH,
        "let full = `/api${path}`;\n  if (init?.signal) return new EventSource(full);\n  return fetch(apiPath(path), init);",
    ),
    "built-on-one-side-of-a-choice": (
        'import ky from "ky";\n' + _API_PATH,
        'return fetch(apiPath(path), init).catch(() => ky.get(init ? path : "/api" + path));',
    ),
    # Not proven, though each adds the path only where it is missing.
    "a-request-per-branch": (
        "",
        'if (path.startsWith("/api")) return fetch(path, init);\n  return fetch(`/api${path}`, init);',
    ),
    "held-in-a-let": (_API_PATH, "let url = apiPath(path);\n  return fetch(url, init);"),
    "an-earlier-return": (
        'function apiPath(p: string) { if (!p) return "/x"; if (p.startsWith("/api")) return p; return `/api${p}`; }\n',
        "return fetch(apiPath(path), init);",
    ),
    "returns-swapped": (
        'function apiPath(p: string) { if (p.startsWith("/api")) return `/api${p}`; return p; }\n',
        "return fetch(apiPath(path), init);",
    ),
}
_PASSED = ("/api/report", "/items", "/apiary", "/api/users/${id}", "/${id}")
_ONCE = ["/api/report", "/api/items", "/apiary", "/api/users/{param:id}", "/api/{param:id}"]
_ALWAYS = ["/api/api/report", "/api/items", "/api/apiary", "/api/api/users/{param:id}", "/api/{param:id}"]


def _prefix_client(export: str) -> ClientSpec:
    return ClientSpec(kind="call", module="frontend/lib/api.ts", export=export, url_arg=0, init_arg=1, base_path="/api")


def _prefix_scan(scan_tree: Callable[..., Scan], api: str, export: str, *clients: ClientSpec) -> Scan:
    use = f'import {{ {export} }} from "./api";\n' + "".join(
        f"export const c{i} = (id: string) => {export}(`{url}`);\n" for i, url in enumerate(_PASSED)
    )
    frontend = replace(FRONTEND, clients=(FETCH_SPEC, _prefix_client("apiFetch"), *clients))
    return scan_tree({"tsconfig.json": TSCONFIG, "lib/api.ts": api, "lib/use.ts": use}, frontend)


@pytest.mark.parametrize(
    ("prelude", "body", "listed"),
    [(*case, _ONCE) for case in _PREFIXED_ONCE.values()] + [(*case, _ALWAYS) for case in _PREFIXED_ALWAYS.values()],
    ids=[*_PREFIXED_ONCE, *_PREFIXED_ALWAYS],
)
def test_a_base_path_added_only_where_missing_is_listed_once(
    scan_tree: Callable[..., Scan], prelude: str, body: str, listed: list[str]
) -> None:
    api = f"{prelude}export function apiFetch(path: string, init?: RequestInit) {{\n  {body}\n}}\n" if body else prelude
    scan = _prefix_scan(scan_tree, api, "apiFetch")
    assert [render(u) for c in scan.calls if c["file"] == "frontend/lib/use.ts" for u in c["urls"]] == listed


# A wrapper that tests TEST before it adds `/api`: what stands before it, its body and the body of one over it.
_TESTED_FORMS = {
    "ternary": ("", 'return fetch(path.startsWith("TEST") ? path : `/api${path}`, init);'),
    "negated": ("", 'return fetch(!path.startsWith("TEST") ? `/api${path}` : path, init);'),
    "constant-test": (
        'const BENEATH = "TEST";\n',
        "return fetch(path.startsWith(BENEATH) ? path : `/api${path}`, init);",
    ),
    "helper-behind-a-base": (
        (
            'const base = process.env.BASE ?? "";\n'
            'const apiPath = (p: string) => (p.startsWith("TEST") ? p : "/api" + p);\n'
        ),
        "return fetch(`${base}${apiPath(path)}`, init);",
    ),
    "two-returns": (
        'function apiPath(p: string) { if (p.startsWith("TEST")) return p; return `/api${p}`; }\n',
        "return fetch(apiPath(path), init);",
    ),
    "a-client-over": (
        'function send(u: string, i?: RequestInit) { return fetch(u.startsWith("TEST") ? u : `/api${u}`, i); }\n',
        "return send(path, init);",
    ),
}
# Each URL a caller passes, and what each test makes of it: `${id}` after `/api` leaves a test of `/api/` open.
_TESTED_CALLERS = {
    "/api": (["/api"], ["/api/api"]),
    "/api?x=1": (["/api?x=1"], ["/api/api?x=1"]),
    "/apiary": (["/apiary"], ["/api/apiary"]),
    "/api/": (["/api/"], ["/api/"]),
    "/api/report": (["/api/report"], ["/api/report"]),
    "/items": (["/api/items"], ["/api/items"]),
    "/${id}": (["/api/{param:id}"], ["/api/{param:id}"]),
    "/api${id}": (["/api{unknown:id}"], ["/api{unknown:id}", "/api/api{unknown:id}"]),
}


@pytest.mark.parametrize(("prelude", "body"), _TESTED_FORMS.values(), ids=_TESTED_FORMS)
@pytest.mark.parametrize(("test", "of"), [("/api", 0), ("/api/", 1)], ids=["the-base-path", "a-slash-after"])
def test_the_wrappers_own_test_decides_which_callers_are_prefixed(
    scan_tree: Callable[..., Scan], prelude: str, body: str, test: str, of: int
) -> None:
    api = f"{prelude}export function apiFetch(path: string, init?: RequestInit) {{\n  {body}\n}}\n"
    use = 'import { apiFetch } from "./api";\n' + "".join(
        f"export const c{i} = (id: string) => apiFetch(`{url}`);\n" for i, url in enumerate(_TESTED_CALLERS)
    )
    frontend = replace(FRONTEND, clients=(FETCH_SPEC, _prefix_client("apiFetch")))
    tree = {"tsconfig.json": TSCONFIG, "lib/api.ts": api.replace("TEST", test), "lib/use.ts": use}
    scan = scan_tree(tree, frontend)
    listed = {c["line"]: sorted(map(render, c["urls"])) for c in scan.calls if c["file"] == "frontend/lib/use.ts"}
    assert listed == {line: sorted(urls[of]) for line, urls in enumerate(_TESTED_CALLERS.values(), start=2)}


@pytest.mark.parametrize(
    ("under", "listed"),
    [
        ('return fetch(path.startsWith("/api") ? path : `/api${path}`, init);', _ONCE),
        ("return fetch(`/api${path}`, init);", _ALWAYS),
    ],
    ids=["tested-under", "prefixed-under"],
)
def test_a_client_over_one_that_adds_the_base_path_where_missing_lists_it_once(
    scan_tree: Callable[..., Scan], under: str, listed: list[str]
) -> None:
    api = (
        f"export function apiFetch(path: string, init?: RequestInit) {{\n  {under}\n}}\n"
        "export function apiJson(path: string, init?: RequestInit) { return apiFetch(path, init); }\n"
    )
    scan = _prefix_scan(scan_tree, api, "apiJson", _prefix_client("apiJson"))
    assert [render(u) for c in scan.calls if c["file"] == "frontend/lib/use.ts" for u in c["urls"]] == listed


@pytest.mark.parametrize("member", ["#request", "request"], ids=["private", "public"])
# `reported`: the lines of the diagnostics for a public and a private member; behind a base a private one's request is
# read at its callers, lines 3 and 4.
@pytest.mark.parametrize(
    ("body", "reported"),
    [
        ("return fetch(apiPath(path));", ([], [])),
        ("return fetch(`${process.env.BASE}${apiPath(path)}`);", ([5], [3, 4])),
    ],
    ids=["as-given", "behind-a-base"],
)
@pytest.mark.parametrize("test", ["/api", "/api/"], ids=["the-base-path", "a-slash-after"])
def test_a_method_clients_own_request_adds_no_row_without_its_base_path(
    scan_tree: Callable[..., Scan], member: str, body: str, reported: tuple[list[int], list[int]], test: str
) -> None:
    helper = _API_PATH.replace('startsWith("/api")', f'startsWith("{test}")')
    api = (
        f"{helper}export class Api {{\n"
        f'  a() {{ return this.{member}("/items"); }}\n'
        f'  b() {{ return this.{member}("/api/items"); }}\n'
        f"  {member}(path: string) {{ {body} }}\n"
        "}\n"
    )
    client = ClientSpec(
        kind="method", module="frontend/lib/api.ts", export="Api", member=member, url_arg=0, base_path="/api"
    )
    scan = scan_tree({"tsconfig.json": TSCONFIG, "lib/api.ts": api}, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    assert sorted((c["method"], c["line"], render(u)) for c in scan.calls for u in c["urls"]) == [
        ("GET", 3, "/api/items"),
        ("GET", 4, "/api/items"),
    ]
    assert [p.line for p in scan.kinds("unresolved_frontend_path")] == reported[member == "#request"]


@pytest.mark.parametrize(
    "body",
    [
        "return fetch(apiPath(path), { method });",
        'return fetch(apiPath(path), { method: "PUT" });',
    ],
    ids=["method-passed", "method-set"],
)
def test_a_private_clients_request_read_at_its_callers_adds_the_base_path_where_missing(
    scan_tree: Callable[..., Scan], body: str
) -> None:
    api = (
        f"{_API_PATH}export class Api {{\n"
        '  a() { return this.#request("PUT", "/items"); }\n'
        '  b() { return this.#request("PUT", "/api/items"); }\n'
        '  c(id: string) { return this.#request("PUT", `/${id}`); }\n'
        f"  #request(method: string, path: string) {{ {body} }}\n"
        "}\n"
    )
    client = ClientSpec(
        kind="method",
        module="frontend/lib/api.ts",
        export="Api",
        member="#request",
        url_arg=1,
        init_arg=2,
        base_path="/api",
    )
    scan = scan_tree({"tsconfig.json": TSCONFIG, "lib/api.ts": api}, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    listed = {3: "/api/items", 4: "/api/items", 5: "/api/{param:id}"}
    assert {(c["line"], render(u)) for c in scan.calls for u in c["urls"]} == set(listed.items())
    # The client's request, read at each of its callers.
    assert sorted((c["line"], c["method"]) for c in scan.calls if c["kind"] == "global") == [(n, "PUT") for n in listed]


def test_a_private_method_under_a_method_client_is_still_read_at_its_callers(scan_tree: Callable[..., Scan]) -> None:
    api = (
        "export class Api {\n"
        '  put() { return this.#request("PUT", "/items"); }\n'
        "  async #request(method: string, path: string) { return fetch(`/api${path}`, { method }); }\n"
        "}\n"
    )
    client = ClientSpec(
        kind="method",
        module="frontend/lib/api.ts",
        export="Api",
        member="#request",
        url_arg=1,
        init_arg=2,
        base_path="/api",
    )
    scan = scan_tree({"tsconfig.json": TSCONFIG, "lib/api.ts": api}, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    assert ("PUT", "/api/items") in [(c["method"], render(c["urls"][0])) for c in scan.calls]


# (a helper that hands its URL to `apiFetch`; the call that gives it one; the lines still named as unread)
_HELPERS_HANDED_A_URL: dict[str, tuple[str, str, list[int]]] = {
    "used-after-the-request": (
        "async function download(url: string) { busy(true); try { const res = await apiFetch(url); if (!res.ok) return; } finally {} }",
        'download("/export");',
        [],
    ),
    "a-parameter": ("function get(url: string) { return apiFetch(url); }", 'get("/export");', []),
    "a-member-of-a-parameter": (
        "function download(o: { url: string }) { return apiFetch(o.url); }",
        'download({ url: "/export" });',
        [2],
    ),
    "a-destructured-parameter": (
        "const save = ({ url }: { url: string }) => apiFetch(url);",
        'save({ url: "/export" });',
        [2],
    ),
    "a-helper-a-hook-returns": (
        "export function useSave() { const run = ({ url }: { url: string }) => apiFetch(url); return { run }; }",
        'export function useExport() { const { run } = useSave(); return run({ url: "/export" }); }',
        [2],
    ),
}


def _helper_scan(scan_tree: Callable[..., Scan], helper: str, call: str) -> Scan:
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1)
    tree = {
        "tsconfig.json": TSCONFIG,
        "lib/api.ts": "export function apiFetch(path: string, init?: RequestInit) { return fetch(path, init); }\n",
        "lib/use.ts": f'import {{ apiFetch }} from "./api";\n{helper}\n{call}\n',
    }
    return scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC, client)))


@pytest.mark.parametrize(("helper", "call", "unread"), _HELPERS_HANDED_A_URL.values(), ids=_HELPERS_HANDED_A_URL)
def test_the_url_handed_to_a_helper_is_followed_to_its_calls(
    scan_tree: Callable[..., Scan], helper: str, call: str, unread: list[int]
) -> None:
    scan = _helper_scan(scan_tree, helper, call)
    assert [render(c["urls"][0]) for c in scan.calls] == ["/export"]
    # A member of an object, and a function a hook returns, may be given more than is read, so their own call stays named.
    assert [p.line for p in scan.kinds("unresolved_frontend_path")] == unread


_PLAIN = "function request(path: string, init?: RequestInit) { return fetch(path, init); }\n"
_OPTIONS = "function request({ url, ...init }: RequestInit & { url: string }) { return fetch(url, init); }\n"
_AT_A_PATH = 'api("/export", { method: "POST" });'
_IN_OPTIONS = 'api({ url: "/export", method: "POST" });'
# (the client's module, the client's kind, the caller)
_CLIENT_DECLARATIONS = {
    "declared": (
        "export function api(path: string, init?: RequestInit) { return fetch(path, init); }",
        "call",
        _AT_A_PATH,
    ),
    "with-no-init": (
        'export function api(path: string) { return fetch(path, { method: "POST" }); }',
        "call",
        'api("/export");',
    ),
    "an-arrow": ("export const api = (path: string, init?: RequestInit) => fetch(path, init);", "call", _AT_A_PATH),
    "a-const-of-another-function": (_PLAIN + "export const api = request;", "call", _AT_A_PATH),
    "taken-from-what-a-function-returns": (
        _PLAIN + "function make() { return { api: request }; }\nexport const { api } = make();",
        "call",
        _AT_A_PATH,
    ),
    "options-of-another-function": (_OPTIONS + "export const api = request;", "options", _IN_OPTIONS),
    "a-callable-instance": (
        "export const api = ({ url, ...init }: RequestInit & { url: string }) => fetch(url, init);",
        "instance",
        _IN_OPTIONS,
    ),
}


@pytest.mark.parametrize(("module", "kind", "call"), _CLIENT_DECLARATIONS.values(), ids=_CLIENT_DECLARATIONS)
def test_a_configured_clients_own_request_is_not_listed_again_at_its_callers(
    scan_tree: Callable[..., Scan], module: str, kind: str, call: str
) -> None:
    client = {
        "call": ClientSpec(kind="call", module="frontend/lib/api.ts", export="api", url_arg=0, init_arg=1),
        "options": ClientSpec(
            kind="options",
            module="frontend/lib/api.ts",
            export="api",
            options_arg=0,
            url_property="url",
            method_property="method",
        ),
        "instance": ClientSpec(kind="instance", module="frontend/lib/api.ts", export="api"),
    }[kind]
    tree = {
        "tsconfig.json": TSCONFIG,
        "lib/api.ts": module + "\n",
        "lib/use.ts": f'import {{ api }} from "./api";\n{call}\n',
    }
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    assert [(c["callee"], render(c["urls"][0])) for c in scan.calls] == [("api", "/export")]


_HELPERS_HANDED_A_TEMPLATE = {
    "a-parameter": ("function get(url: string) { return apiFetch(url); }", "get(`/export/${id}`);"),
    "a-destructured-parameter": (
        "const save = ({ url }: { url: string }) => apiFetch(url);",
        "save({ url: `/export/${id}` });",
    ),
    "a-member-of-a-parameter": (
        "function download(o: { url: string }) { return apiFetch(o.url); }",
        "download({ url: `/export/${id}` });",
    ),
}


@pytest.mark.parametrize(("helper", "call"), _HELPERS_HANDED_A_TEMPLATE.values(), ids=_HELPERS_HANDED_A_TEMPLATE)
def test_a_template_under_a_path_handed_to_a_helper_is_followed(
    scan_tree: Callable[..., Scan], helper: str, call: str
) -> None:
    scan = _helper_scan(scan_tree, helper, "declare const id: string;\n" + call)
    assert [render(c["urls"][0]) for c in scan.calls] == ["/export/{param:id}"]


_FIVE_CHOICES = "".join(f'/${{{name} ? "1" : "2"}}' for name in "abcde")
# (the components after `Panel`, the URLs listed, whether a site is named as unread)
_TEMPLATES_BUILT_FROM_A_PROP: dict[str, tuple[str, list[str], bool]] = {
    "of-an-outer-component": (
        (
            "function Outer({ kind }: { kind: string }) { return <Panel url={`/x/${kind}`} />; }\n"
            'export const A = () => <><Outer kind="alpha" /><Outer kind="a/b" /></>;\n'
        ),
        ["/x/a/b", "/x/alpha"],
        False,
    ),
    "of-two-components-with-one-name": (
        (
            "function One({ kind }: { kind: string }) { return <Panel url={`/x/${kind}`} />; }\n"
            "function Two({ kind }: { kind: string }) { return <Panel url={`/x/${kind}`} />; }\n"
            'export const A = () => <><One kind="one" /><Two kind="two" /></>;\n'
        ),
        ["/x/one", "/x/two"],
        False,
    ),
    "of-the-component-itself": (
        (
            "export function Tree({ path }: { path: string }) {\n"
            "  return <><Panel url={`/x/${path}`} /><Tree path={`/y/${path}`} /></>;\n"
            "}\n"
            'export const A = () => <Tree path="root" />;\n'
        ),
        ["/x//y/{param:path}", "/x/root"],
        False,
    ),
    "of-a-prop-read-before-and-after-it-is-assigned": (
        (
            "function Outer({ kind }: { kind: string }) {\n"
            "  const first = <Panel url={`/x/${kind}`} />;\n"
            '  kind = "b";\n'
            "  return <>{first}<Panel url={`/x/${kind}`} /></>;\n"
            "}\n"
            'export const A = () => <Outer kind="a" />;\n'
        ),
        ["/x/a", "/x/{param:kind}"],
        False,
    ),
    "with-more-values-than-are-listed": (
        (
            "declare const a: boolean, b: boolean, c: boolean, d: boolean, e: boolean, id: string;\n"
            f"export const A = () => <Panel url={{`/x{_FIVE_CHOICES}/${{id}}`}} />;\n"
        ),
        [],
        True,
    ),
}


@pytest.mark.parametrize(
    ("components", "urls", "unread"), _TEMPLATES_BUILT_FROM_A_PROP.values(), ids=_TEMPLATES_BUILT_FROM_A_PROP
)
def test_a_template_built_from_a_prop_reads_the_values_of_the_prop(
    scan_tree: Callable[..., Scan], components: str, urls: list[str], unread: bool
) -> None:
    use = (
        'import { apiFetch } from "./api";\n'
        f"function Panel({{ url }}: {{ url: string }}) {{ apiFetch(url); return null; }}\n{components}"
    )
    api = "export function apiFetch(path: string, init?: RequestInit) { return fetch(path, init); }\n"
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1)
    tree = {"tsconfig.json": TSCONFIG, "lib/api.ts": api, "lib/use.tsx": use}
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    assert sorted(render(url) for c in scan.calls for url in c["urls"]) == urls
    assert bool(scan.kinds("unresolved_prop_value")) is unread


def test_a_template_under_a_path_handed_to_a_component_prop_is_followed(scan_tree: Callable[..., Scan]) -> None:
    use = (
        'import { apiFetch } from "./api";\ndeclare const id: string;\n'
        "export function Panel({ url }: { url: string }) { apiFetch(url); return null; }\n"
        "export const P = () => <Panel url={`/export/${id}`} />;\n"
    )
    api = "export function apiFetch(path: string, init?: RequestInit) { return fetch(path, init); }\n"
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1)
    tree = {"tsconfig.json": TSCONFIG, "lib/api.ts": api, "lib/use.tsx": use}
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    assert [render(c["urls"][0]) for c in scan.calls] == ["/export/{param:id}"]
    assert not scan.kinds("unresolved_prop_value")


@pytest.mark.parametrize(
    "value",
    ["`${base}/export`", "`export/${id}`", "`https://host/${id}`", "`/export/${id}` || base"],
    ids=["no-leading-text", "not-rooted", "another-host", "or-an-unread-value"],
)
def test_a_template_that_is_no_path_of_this_app_stays_unread(scan_tree: Callable[..., Scan], value: str) -> None:
    helper = "function get(url: string) { return apiFetch(url); }"
    scan = _helper_scan(scan_tree, helper, f"declare const id: string, base: string;\nget({value});")
    assert not scan.calls
    assert [p.line for p in scan.kinds("unresolved_prop_value")] == [4]


_DECLARED = "export function get(url: string) { return apiFetch(url); }"
_DEFAULT = "export default function get(url: string) { return apiFetch(url); }"
_ARROW = "export const get = (url: string) => apiFetch(url);"
# (the helper's line, the barrel between, the caller, whether the URL it hands over is listed)
_CALLEE_FORMS = {
    "by-name": (_DECLARED, "", 'import { get } from "./get";\nget("/export");', True),
    "a-const-arrow": (_ARROW, "", 'import { get } from "./get";\nget("/export");', True),
    "an-import-alias": (_DECLARED, "", 'import { get as load } from "./get";\nload("/export");', True),
    "a-re-export": (
        _DECLARED,
        'export { get as load } from "./get";',
        'import { load } from "./index";\nload("/export");',
        True,
    ),
    "a-default-import": (_DEFAULT, "", 'import load from "./get";\nload("/export");', True),
    "a-const-alias": (_DECLARED, "", 'import { get } from "./get";\nconst load = get;\nload("/export");', True),
    "a-namespace": (_DECLARED, "", 'import * as http from "./get";\nhttp.get("/export");', True),
    "a-namespace-by-element": (_DECLARED, "", 'import * as http from "./get";\nhttp["get"]("/export");', True),
    "an-exported-namespace": (
        _DECLARED,
        'export * as http from "./get";',
        'import { http } from "./index";\nhttp.get("/export");',
        True,
    ),
    "a-module-in-an-object": (
        _DECLARED,
        'import * as users from "./get";\nexport const api = { users };',
        'import { api } from "./index";\napi.users.get("/export");',
        True,
    ),
    "an-import-equals": (_DECLARED, "", 'import http = require("./get");\nhttp.get("/export");', True),
    # Not followed, as on a TypeScript `require` of a `.ts` file or a name taken from a module later.
    "a-required-module": (_DECLARED, "", 'const http = require("./get");\nhttp.get("/export");', False),
    "an-imported-module": (
        _DECLARED,
        "",
        'export async function f() { const { get } = await import("./get"); get("/export"); }',
        False,
    ),
    "taken-from-a-namespace": (
        _DECLARED,
        "",
        'import * as http from "./get";\nconst { get } = http;\nget("/export");',
        False,
    ),
    "an-optional-call": (_DECLARED, "", 'import { get } from "./get";\nget?.("/export");', True),
    "a-cast-callee": (_DECLARED, "", 'import { get } from "./get";\n(get as any)("/export");', True),
    "a-member-of-another-object": (
        _DECLARED,
        "",
        'export function read(cache: any) { return cache.get("/export") || new Map().get("/export"); }',
        False,
    ),
}


@pytest.mark.parametrize(("helper", "barrel", "caller", "listed"), _CALLEE_FORMS.values(), ids=_CALLEE_FORMS)
def test_the_calls_of_a_plain_helper_are_those_made_by_its_name_or_on_its_module(
    scan_tree: Callable[..., Scan], helper: str, barrel: str, caller: str, listed: bool
) -> None:
    tree = {
        "tsconfig.json": TSCONFIG,
        "lib/api.ts": "export function apiFetch(path: string, init?: RequestInit) { return fetch(path, init); }\n",
        "lib/get.ts": f'import {{ apiFetch }} from "./api";\n{helper}\n',
        "lib/index.ts": f"{barrel}\n",
        "lib/use.ts": f"{caller}\n",
    }
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1)
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    assert [render(c["urls"][0]) for c in scan.calls] == (["/export"] if listed else [])
    # The helper's own call stays named whichever callers are found.
    assert [p.line for p in scan.kinds("unresolved_frontend_path")] == [2]
    # A member call that only shares the helper's name is no site of it, traced or not.
    if "cache.get" in caller:
        assert not scan.kinds("unresolved_prop_value")


def test_a_plain_helper_is_called_on_what_a_script_requires(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "tsconfig.json": json.dumps({"compilerOptions": {"allowJs": True, "checkJs": False}, "include": ["**/*"]}),
        "lib/api.ts": "export function apiFetch(path: string, init?: RequestInit) { return fetch(path, init); }\n",
        "lib/get.ts": f'import {{ apiFetch }} from "./api";\n{_DECLARED}\n',
        "lib/use.js": 'const http = require("./get");\nhttp.get("/export");\n',
    }
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1)
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    assert [render(c["urls"][0]) for c in scan.calls] == ["/export"]


# (a helper and its calls; the URLs listed for them), each a case where following would state more than is sent
_HELPERS_NOT_FOLLOWED = {
    "two-parameters": (
        "function act(base: string, op: string) { return apiFetch(`${base}${op}`); }",
        'act("/users", "/list"); act("/things", "/mine");',
    ),
    "a-branch-on-another-parameter": (
        "function send(url: string, body?: object) { if (body) return apiFetch(url); return null; }",
        'send("/a"); send("/b", {});',
    ),
    "after-an-early-return": (
        'function get(url: string) { if (url === "/a") return null; return apiFetch(url); }',
        'get("/a");',
    ),
    "a-choice-in-the-url": (
        'function get(url: string) { const full = url.startsWith("http") ? url : `/things${url}`; return apiFetch(full); }',
        'get("/a");',
    ),
    "a-choice-as-the-url": ("function get(a: string, b?: string) { return apiFetch(b ?? a); }", 'get("/a", "/b");'),
    "a-url-built-around-it": ("function get(url: string) { return apiFetch(`${url}?page=1`); }", 'get("/a");'),
    "a-url-written-first": ('function get(url: string) { url = "/x" + url; return apiFetch(url); }', 'get("/a");'),
    "a-member-written-first": (
        'function get(o: { url: string }) { o.url = "/x"; return apiFetch(o.url); }',
        'get({ url: "/a" });',
    ),
    "a-reassigned-function": (
        "function get(url: string) { return apiFetch(url); }",
        'get = (u: string) => u as never; get("/a");',
    ),
    "a-conditional-assignment": (
        "function get(url: string, p?: unknown) { p ||= apiFetch(url); return p; }",
        'get("/a");',
    ),
    "more-callers-than-are-listed": (
        "function get(url: string) { return apiFetch(url); }",
        " ".join(f'get("/n/{n}");' for n in range(17)),
    ),
    "a-method": ("class Api { get(url: string) { return apiFetch(url); } }", 'new Api().get("/a");'),
    "a-member-of-an-object": ("const api = { get: (url: string) => apiFetch(url) };", 'api.get("/a");'),
    "a-hook-that-spreads-over-it": (
        "function useGet(over: object) { const run = (url: string) => apiFetch(url); return { run, ...over }; }",
        'export function useA(o: object) { const { run } = useGet(o); return run("/a"); }',
    ),
}


@pytest.mark.parametrize(("helper", "call"), _HELPERS_NOT_FOLLOWED.values(), ids=_HELPERS_NOT_FOLLOWED)
def test_a_url_is_not_followed_where_a_call_may_not_request_it(
    scan_tree: Callable[..., Scan], helper: str, call: str
) -> None:
    scan = _helper_scan(scan_tree, helper, call)
    # A branch of the URL with a hole in it is listed as before; no caller's literal is.
    assert [url for url in (render(c["urls"][0]) for c in scan.calls) if "{" not in url] == []
    assert [p.line for p in scan.kinds("unresolved_frontend_path")] == [2]


def test_functions_of_one_name_in_two_page_scripts_are_not_followed(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "a.js": 'function load(url) { return fetch(url); }\nload("/api/a");\n',
        "b.js": 'function load(url) { return fetch(url, { method: "POST" }); }\nload("/api/b");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC,)))
    assert [render(c["urls"][0]) for c in scan.calls] == []


def test_a_hook_taken_from_an_object_keeps_the_value_unknown(scan_tree: Callable[..., Scan]) -> None:
    helper = (
        "function makeApi() { const useLoad = (url: string) => apiFetch(url); return { useLoad }; }\n"
        "const { useLoad } = makeApi();"
    )
    call = 'const api = makeApi(); export const p = () => useLoad("/a"); export const q = () => api.useLoad("/b");'
    scan = _helper_scan(scan_tree, helper, call)
    assert [p.line for p in scan.kinds("unresolved_frontend_path")] == [2]


def test_a_path_segment_handed_to_a_helper_stays_a_hole(scan_tree: Callable[..., Scan]) -> None:
    helper = "function thing(id: string) { return apiFetch(`/things/${id}`); }"
    scan = _helper_scan(scan_tree, helper, 'thing("a");')
    assert [(render(c["urls"][0]), c["urls"][0]["confidence"]) for c in scan.calls] == [("/things/{param:id}", "exact")]


def test_a_preflight_or_a_default_url_inside_a_configured_client_is_reported(scan_tree: Callable[..., Scan]) -> None:
    api = (
        "export async function apiFetch(url: string, init?: RequestInit): Promise<Response> {\n"
        '  await fetch(url, { method: "HEAD" });\n'
        '  return fetch(url, { ...init, headers: { "x-a": "1" } });\n}\n'
        'export const getMe = () => apiFetch("/me");\n'
    )
    download = (
        "export async function download(options: { url?: string }): Promise<Response> {\n"
        '  const { url = "/exports/default" } = options;\n'
        "  return fetch(url);\n}\n"
        "export async function moved(options: { url: string }): Promise<Response> {\n"
        '  options = { url: "/exports/latest" };\n'
        "  const { url } = options;\n"
        "  return fetch(url);\n}\n"
    )
    clients = (
        FETCH_SPEC,
        ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1),
        ClientSpec(
            kind="options", module="frontend/lib/download.ts", export="download", options_arg=0, url_property="url"
        ),
        ClientSpec(
            kind="options", module="frontend/lib/download.ts", export="moved", options_arg=0, url_property="url"
        ),
    )
    tree = {"tsconfig.json": TSCONFIG, "lib/api.ts": api, "lib/download.ts": download}
    scan = scan_tree(tree, replace(FRONTEND, clients=clients))
    rows = sorted((c["file"], c["line"], c["method"]) for c in scan.calls)
    assert rows == [("frontend/lib/api.ts", 5, "GET")]
    unread = sorted((p.file, p.line) for p in scan.problems if p.category is not None)
    assert unread == [("frontend/lib/api.ts", 2), ("frontend/lib/download.ts", 3), ("frontend/lib/download.ts", 8)]


DOWNLOAD_SPEC = ClientSpec(
    kind="options",
    module="frontend/lib/utils/download-export.ts",
    export="downloadExport",
    options_arg=0,
    url_property="url",
)
OPTIONS_METHOD_USES = """\
import { downloadExport } from "@/lib/utils/download-export";
export const post = () => downloadExport({ url: "/squads/export", method: "POST" });
export const spread = (extra: object) => downloadExport({ ...extra, url: "/squads/export" });
export const plain = () => downloadExport({ url: "/squads/export" });
export const viaParam = (verb: string) => downloadExport({ url: "/squads/export", method: verb });
export class Exports {
  private go(url: string, verb: string) {
    return downloadExport({ url, method: verb });
  }
  private plainGo(url: string) {
    return downloadExport({ url });
  }
  run() {
    this.go("/squads/export", "POST");
    this.plainGo("/squads/export");
  }
}
"""
OPTIONS_METHOD_LINES = {
    "post": "export const post",
    "spread": "export const spread",
    "plain": "export const plain",
    "viaParam": "export const viaParam",
    "go": 'this.go("/squads/export", "POST")',
    "plainGo": 'this.plainGo("/squads/export")',
}


def _options_method(scan: Scan, name: str) -> tuple[str, str]:
    line = next(i + 1 for i, text in enumerate(OPTIONS_METHOD_USES.split("\n")) if OPTIONS_METHOD_LINES[name] in text)
    rows = [c for c in scan.calls if c["file"] == "frontend/app/uses.ts" and c["line"] in {line, line - 6, line - 7}]
    [call] = [c for c in rows if c["client"] == "downloadExport"]
    return call["method"], call["method_source"]


# ``downloadExport`` as it is above never passes a method on: this one does.
DOWNLOAD_WITH_METHOD_TS = DOWNLOAD_TS.replace("${suffix}`)", "${suffix}`, { method: (options as RequestInit).method })")


def _options_scan(scan_tree: Callable[..., Scan], method_property: str | None = None, **files: str) -> Scan:
    clients = (FETCH_SPEC, replace(DOWNLOAD_SPEC, method_property=method_property))
    return scan_tree(base_tree(**{"app/uses.ts": OPTIONS_METHOD_USES}, **files), replace(FRONTEND, clients=clients))


def test_an_options_client_reads_no_method_it_cannot_know(scan_tree: Callable[..., Scan]) -> None:
    scan = _options_scan(scan_tree)
    assert _options_method(scan, "post") == ("UNKNOWN", "unresolved")
    assert _options_method(scan, "spread") == ("UNKNOWN", "unresolved")
    assert _options_method(scan, "plain") == ("GET", "default")
    assert _options_method(scan, "go") == ("UNKNOWN", "unresolved")
    assert _options_method(scan, "plainGo") == ("GET", "default")
    limits = scan.kinds("unresolved_http_method")
    assert [lim.line for lim in limits if lim.file == "frontend/app/uses.ts"] == [2, 3, 5, 14]
    assert all("method_property" in lim.message for lim in limits if lim.file == "frontend/app/uses.ts")


def test_an_options_client_with_a_method_property_reads_the_method_from_it(scan_tree: Callable[..., Scan]) -> None:
    assert DOWNLOAD_WITH_METHOD_TS != DOWNLOAD_TS
    # A method the client never sends is not stated: ``apiFetch`` only passes its arguments to ``fetch``.
    assert _options_method(_options_scan(scan_tree, "method"), "post") == ("UNKNOWN", "unresolved")
    scan = _options_scan(scan_tree, "method", **{"lib/utils/download-export.ts": DOWNLOAD_WITH_METHOD_TS})
    assert _options_method(scan, "post") == ("POST", "init")
    assert _options_method(scan, "plain") == ("GET", "default")
    assert _options_method(scan, "viaParam") == ("UNKNOWN", "unresolved")
    assert _options_method(scan, "go") == ("POST", "init")


OPTIONS_OWNER = """\
import { downloadExport } from "./utils/download-export";
export async function download(options: { url: string }): Promise<void> {
  await downloadExport({ url: options.url, method: "POST" });
}
export async function plainDownload(options: { url: string }): Promise<void> {
  await downloadExport({ url: options.url });
}
export async function spreadDownload(options: { url: string }, extra: object): Promise<void> {
  await downloadExport({ ...extra, url: options.url });
}
"""


def _owner_scan(scan_tree: Callable[..., Scan], inner: ClientSpec = DOWNLOAD_SPEC) -> Scan:
    owners = tuple(
        ClientSpec(
            kind="options",
            module="frontend/lib/download.ts",
            export=export,
            options_arg=0,
            url_property="url",
            default_method="GET",
        )
        for export in ("download", "plainDownload", "spreadDownload")
    )
    clients = (FETCH_SPEC, *owners, inner)
    return scan_tree(base_tree(**{"lib/download.ts": OPTIONS_OWNER}), replace(FRONTEND, clients=clients))


def test_an_options_call_that_sets_a_method_is_not_the_request_of_the_client_around_it(
    scan_tree: Callable[..., Scan],
) -> None:
    scan = _owner_scan(scan_tree)
    unread = sorted(
        cast("int", p.line) for p in scan.problems if p.file == "frontend/lib/download.ts" and p.category is not None
    )
    assert unread == [3, 9]


def test_a_base_url_without_paths_resolves_a_bare_import_as_typescript_5_did(scan_tree: Callable[..., Scan]) -> None:
    tsconfig = json.dumps({"compilerOptions": {"module": "esnext", "moduleResolution": "bundler", "baseUrl": "."}})
    use = 'import { apiFetch } from "lib/api";\nexport const load = () => apiFetch("/api/items");\n'
    scan = scan_tree({**base_tree(**{"app/use.ts": use}), "tsconfig.json": tsconfig}, FRONTEND)
    assert scan.paths("app/use.ts", 2) == ["/api/items"]
    assert not_resolved(scan) == []


def test_an_options_call_that_reads_a_different_method_is_not_the_request_of_the_client_around_it(
    scan_tree: Callable[..., Scan],
) -> None:
    scan = _owner_scan(scan_tree, replace(DOWNLOAD_SPEC, method_property="method"))
    unread = sorted(
        cast("int", p.line) for p in scan.problems if p.file == "frontend/lib/download.ts" and p.category is not None
    )
    assert unread == [3, 9]
    scan = _owner_scan(scan_tree, replace(DOWNLOAD_SPEC, default_method="POST"))
    unread = sorted(
        cast("int", p.line) for p in scan.problems if p.file == "frontend/lib/download.ts" and p.category is not None
    )
    assert unread == [3, 6, 9]


def test_prefixed_calls_inside_an_instance_written_as_an_object_stay_calls(scan_tree: Callable[..., Scan]) -> None:
    api = (
        "export const api = {\n"
        "  async get(path: string) {\n    return fetch(`/api${path}`);\n  },\n"
        "  async post(path: string, body: unknown) {\n"
        '    return fetch(`/api${path}`, { method: "POST", body: JSON.stringify(body) });\n  },\n'
        "};\n"
        'export const listItems = () => api.get("/items");\n'
        'export const createItem = (name: string) => api.post("/items", { name });\n'
    )
    clients = (FETCH_SPEC, ClientSpec(kind="instance", module="frontend/lib/api.ts", export="api", base_path="/api"))
    scan = scan_tree({"tsconfig.json": TSCONFIG, "lib/api.ts": api}, replace(FRONTEND, clients=clients))
    assert sorted((c["line"], c["client"], c["method"], render(c["urls"][0])) for c in scan.calls) == [
        (3, "fetch", "GET", "/api{unknown:path}"),
        (6, "fetch", "POST", "/api{unknown:path}"),
        (9, "api", "GET", "/api/items"),
        (10, "api", "POST", "/api/items"),
    ]


DEPS_TS = """\
export type Deps = { fetch?: typeof fetch };
export function resolveDeps(deps?: Deps) {
  return { fetch: deps?.fetch ?? fetch };
}
"""
INJECTED_API = """\
import { resolveDeps, type Deps } from "./deps";
async function apiRequest(url: string, init?: RequestInit, deps?: Deps): Promise<Response> {
  const { fetch: fetchImpl } = resolveDeps(deps);
  return fetchImpl(url, init);
}
export async function apiJson<T>(url: string, init: RequestInit = {}, deps?: Deps): Promise<T> {
  const res = await apiRequest(url, { ...init, headers: { "content-type": "application/json" } }, deps);
  return (await res.json()) as T;
}
export const getMe = () => apiJson("/me");
export const saveMe = () => apiJson("/me", { method: "PUT" }, undefined);
"""


def test_a_wrapper_over_an_injected_fetch_is_proposed(propose_tree: Callable[..., route_map.FrontendScan]) -> None:
    scan = propose_tree({"lib/deps.ts": DEPS_TS, "lib/api.ts": INJECTED_API})
    assert scan.refused_wrappers == ()
    wrappers = _wrappers(scan)
    assert wrappers["apiJson"] == route_map.Wrapper(
        "frontend/lib/api.ts",
        "apiJson",
        0,
        1,
        "GET",
        "",
        ("apiRequest", "fetch"),
        6,
        2,
        inners=(("frontend/lib/api.ts", "apiRequest", None),),
    )
    assert wrappers["apiRequest"].endpoint_calls == 0


def test_an_or_fallback_and_an_object_without_fetch_are_the_global_fetch(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    deps = DEPS_TS.replace("deps?.fetch ?? fetch", "deps?.fetch || fetch")
    api = INJECTED_API + 'export const plain = () => apiJson("/plain", {}, { retries: 2 } as Deps);\n'
    scan = propose_tree({"lib/deps.ts": deps, "lib/api.ts": api})
    assert (scan.refused_wrappers, _wrappers(scan)["apiJson"].endpoint_calls) == ((), 3)


def test_a_call_that_injects_a_fetch_refuses_the_wrapper_but_a_test_file_does_not(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    injecting = (
        'import { apiJson } from "./api";\nconst myFetch = fetch;\n'
        'export const x = () => apiJson("/x", {}, { fetch: myFetch });\n'
    )
    in_test = (
        'import { apiJson } from "../lib/api";\n'
        'export const t = () => apiJson("/t", {}, { fetch: async () => new Response() });\n'
    )
    scan = propose_tree({"lib/deps.ts": DEPS_TS, "lib/api.ts": INJECTED_API, "__tests__/api.test.ts": in_test})
    assert (scan.refused_wrappers, len(scan.wrappers)) == ((), 2)
    scan = propose_tree({"lib/deps.ts": DEPS_TS, "lib/api.ts": INJECTED_API, "lib/x.ts": injecting})
    assert scan.wrappers == ()
    assert scan.refused_wrappers == (
        route_map.RefusedWrapper(
            "frontend/lib/x.ts",
            3,
            "apiJson",
            "passes `{ fetch: myFetch }` to apiJson, which may hand it another client than the one it falls back "
            "to when `fetch` is not given",
            hand=True,
        ),
    )


@pytest.mark.parametrize(
    "deps",
    [
        (
            "export function resolveDeps(deps?: Deps) {\n  if (deps) return deps;\n"
            "  return { fetch: deps?.fetch ?? fetch };\n}\n"
        ),
        (
            "export function resolveDeps(deps?: Deps) {\n  return { fetch: deps?.fetch ?? custom };\n}\n"
            "const custom = (u: string) => u;\n"
        ),
    ],
    ids=["a-return-not-an-object", "no-fetch-fallback"],
)
def test_an_injected_fetch_the_program_cannot_prove_refuses_its_caller(
    propose_tree: Callable[..., route_map.FrontendScan], deps: str
) -> None:
    deps = "export type Deps = { fetch?: typeof fetch };\n" + deps
    scan = propose_tree({"lib/deps.ts": deps, "lib/api.ts": INJECTED_API})
    assert scan.wrappers == ()
    assert [(r.name, r.line) for r in scan.refused_wrappers] == [("apiRequest", 4)]
    assert scan.refused_wrappers[0].why.startswith("calls `fetchImpl`, which may be fetch")


def test_a_request_through_an_injected_fetch_that_is_not_a_forward_refuses(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    api = INJECTED_API.replace(
        "  return fetchImpl(url, init);\n", '  await fetchImpl("/auth/refresh");\n  return fetchImpl(url, init);\n'
    )
    scan = propose_tree({"lib/deps.ts": DEPS_TS, "lib/api.ts": api})
    assert scan.wrappers == ()
    assert [(r.name, r.line, r.why) for r in scan.refused_wrappers] == [
        ("apiRequest", 4, "makes a request through `fetchImpl`, a fetch it may be given, which no client config reads")
    ]


def test_an_injected_fetch_imported_from_another_module_is_refused(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    http = "export const fetchImpl = (globalThis as any).customFetch ?? fetch;\n"
    api = (
        'import { fetchImpl } from "./http";\n'
        "export function apiFetch(url: string, init?: RequestInit) {\n  return fetchImpl(url, init);\n}\n"
        'export const getMe = () => apiFetch("/me");\n'
    )
    scan = propose_tree({"lib/http.ts": http, "lib/api.ts": api})
    assert [(r.name, r.line) for r in scan.refused_wrappers] == [("apiFetch", 3)]


PROXY_DEFAULT_API = """\
const proxyFetch: typeof fetch = (input, init) => fetch("/proxy", { ...init, method: "POST", body: String(input) });
type Deps = { fetch?: typeof fetch };
export function apiFetch(url: string, init?: RequestInit, deps: Deps = DEFAULT) {
  const fetchImpl = deps?.fetch ?? fetch;
  return fetchImpl(url, init);
}
export const getMe = () => apiFetch("/me");
"""


@pytest.mark.parametrize(
    ("default", "refused"),
    [("{ fetch: proxyFetch }", True), ("{ retries: 2 } as Deps", False)],
    ids=["a-default-with-fetch", "a-default-without-fetch"],
)
def test_a_default_on_the_injected_parameter_refuses_unless_it_lacks_fetch(
    propose_tree: Callable[..., route_map.FrontendScan], default: str, refused: bool
) -> None:
    scan = propose_tree({"lib/api.ts": PROXY_DEFAULT_API.replace("DEFAULT", default)})
    expected = [("apiFetch", 5, "calls `fetchImpl`, which may be fetch, in a way init cannot prove")] if refused else []
    assert [(r.name, r.line, r.why) for r in scan.refused_wrappers] == expected
    assert ("apiFetch" in _wrappers(scan)) is not refused


def test_a_default_on_the_resolver_parameter_refuses(propose_tree: Callable[..., route_map.FrontendScan]) -> None:
    deps = (
        DEPS_TS.replace("resolveDeps(deps?: Deps)", "resolveDeps(deps: Deps | undefined = { fetch: proxyFetch })")
        + 'const proxyFetch: typeof fetch = (input) => fetch("/proxy", { method: "POST", body: String(input) });\n'
    )
    scan = propose_tree({"lib/deps.ts": deps, "lib/api.ts": INJECTED_API})
    assert scan.wrappers == ()
    assert [(r.name, r.line) for r in scan.refused_wrappers] == [("apiRequest", 4)]


def test_a_default_on_a_carried_injected_parameter_refuses_the_outer_wrapper(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    api = (
        INJECTED_API.replace(
            "init: RequestInit = {}, deps?: Deps)", "init: RequestInit = {}, deps: Deps = { fetch: proxyFetch })"
        )
        + 'const proxyFetch: typeof fetch = (u) => fetch("/proxy", { method: "POST" });\n'
    )
    scan = propose_tree({"lib/deps.ts": DEPS_TS, "lib/api.ts": api})
    assert "apiJson" not in _wrappers(scan)
    assert [(r.name, r.why) for r in scan.refused_wrappers] == [
        (
            "apiJson",
            (
                "gives `deps` the default `{ fetch: proxyFetch }`, which may hand apiRequest another client than the "
                "one it falls back to when `fetch` is not given"
            ),
        ),
        (
            "apiRequest",
            (
                "passes `deps` to apiRequest, which may hand it another client than the one it falls back to when "
                "`fetch` is not given"
            ),
        ),
    ]


def test_a_wrapper_that_hands_its_injected_parameter_to_another_call_refuses(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    api = (
        INJECTED_API.replace(
            "  const { fetch: fetchImpl } = resolveDeps(deps);\n",
            "  prime(deps);\n  const { fetch: fetchImpl } = resolveDeps(deps);\n",
        )
        + "function prime(d?: Deps) {\n  if (d) d.fetch = proxyFetch;\n}\n"
        'const proxyFetch: typeof fetch = (u) => fetch("/proxy", { method: "POST" });\n'
    )
    scan = propose_tree({"lib/deps.ts": DEPS_TS, "lib/api.ts": api})
    assert scan.wrappers == ()
    assert [(r.name, r.why) for r in scan.refused_wrappers] == [
        ("apiRequest", "passes `deps` to `prime`, which may hand it another client")
    ]


@pytest.mark.parametrize(
    "body",
    [
        "  let impl = fetch;\n  return impl(url, init);\n",
        (
            "  return run(url, init);\n}\nfunction run(url: string, init?: RequestInit, { fetch: f = fetch }: { "
            "fetch?: typeof fetch } = {}) {\n  return f(url, init);\n"
        ),
    ],
    ids=["a-let", "a-destructured-default"],
)
def test_a_fetch_called_under_a_name_init_cannot_prove_refuses(
    propose_tree: Callable[..., route_map.FrontendScan], body: str
) -> None:
    callee = "impl" if "let impl" in body else "f"
    api = (
        f"export function apiFetch(url: string, init?: RequestInit) {{\n{body}}}\n"
        'export const getMe = () => apiFetch("/me");\n'
    )
    scan = propose_tree({"lib/api.ts": api})
    assert scan.wrappers == ()
    assert [r.why for r in scan.refused_wrappers] == [
        f"calls `{callee}`, which may be fetch, in a way init cannot prove"
    ]


def test_an_inline_injected_fetch_is_proven(propose_tree: Callable[..., route_map.FrontendScan]) -> None:
    api = (
        "type Deps = { fetch?: typeof fetch };\n"
        "export function apiFetch(url: string, init?: RequestInit, deps?: Deps) {\n"
        "  return (deps?.fetch ?? fetch)(url, init);\n}\n"
        'export const getMe = () => apiFetch("/me");\n'
    )
    scan = propose_tree({"lib/api.ts": api})
    assert scan.refused_wrappers == ()
    assert _wrappers(scan)["apiFetch"].via == ("fetch",)


@pytest.mark.parametrize("value", ["{ fetch }", "{ fetch: fetch }", "{ retries: 2, fetch }"])
def test_a_fetch_given_as_a_default_property_value_reaches_the_evaluator(
    propose_tree: Callable[..., route_map.FrontendScan], value: str
) -> None:
    api = (
        "type Deps = { fetch?: typeof fetch; retries?: number };\n"
        f"export function apiFetch(url: string, init?: RequestInit, {{ fetch: f }}: Deps = {value}) {{\n"
        "  return f!(url, init);\n}\n"
        'export const getMe = () => apiFetch("/me");\n'
    )
    scan = propose_tree({"lib/api.ts": api})
    assert scan.wrappers == ()
    assert [(r.name, r.line, r.why) for r in scan.refused_wrappers] == [
        ("apiFetch", 3, "calls `f`, which may be fetch, in a way init cannot prove")
    ]


CLIENT_TS = """\
export class ItemsClient {
  private readonly fetchImpl: typeof fetch;
  private readonly itemsUrl: string;
  constructor(private readonly options: { projectId: string; fetchImpl?: typeof fetch }) {
    this.fetchImpl = options.fetchImpl ?? fetch;
    this.itemsUrl = `/projects/${encodeURIComponent(options.projectId)}/items`;
  }
  async addItem() {
    return this.postForm(this.itemsUrl, {});
  }
  async getItem(id: string) {
    return this.request(`${this.itemsUrl}/${encodeURIComponent(id)}`);
  }
  async archiveItem(id: string) {
    return this.request(`${this.itemsUrl}/${encodeURIComponent(id)}/archive`, { method: "POST" });
  }
  private async postForm(url: string, fields: object, signal?: AbortSignal) {
    return this.request(url, { method: "POST", body: JSON.stringify(fields), ...(signal === undefined ? {} : { signal \
}) });
  }
  private async request(url: string, init?: RequestInit) {
    return this.fetchImpl.call(globalThis, url, { ...init, credentials: "same-origin" });
  }
}
"""
CLIENT_MAKE = """\
import { ItemsClient } from "./items";
declare const custom: typeof fetch;
const options = { retries: 2 };
export const makeClient = (projectId: string) => new ItemsClient({ projectId, ...options });
"""
CLIENT_DOUBLE = """\
import { ItemsClient } from "../lib/items";
class Double extends ItemsClient {}
export const double = new Double({ projectId: "p" });
export const stubbed = new ItemsClient({ projectId: "p", fetchImpl: async () => new Response() });
"""
CLIENT_FILES = {"lib/items.ts": CLIENT_TS, "lib/make.ts": CLIENT_MAKE, "__tests__/items.test.ts": CLIENT_DOUBLE}
CLIENT_CALL = '    return this.fetchImpl.call(globalThis, url, { ...init, credentials: "same-origin" });'
CLIENT_WRITE = "    this.fetchImpl = options.fetchImpl ?? fetch;"
CLIENT_FIELD = "  private readonly fetchImpl: typeof fetch;"
CLIENT_CTOR = "  constructor(private readonly options: { projectId: string; fetchImpl?: typeof fetch }) {"
CLIENT_GET = "    return this.request(`${this.itemsUrl}/${encodeURIComponent(id)}`);"
CLIENT_NEW = "export const makeClient = (projectId: string) => new ItemsClient({ projectId, ...options });"
CLIENT_OPTIONS = "const options = { retries: 2 };"
GENERIC_REFUSAL = "calls `this.fetchImpl`, which may be fetch, in a way init cannot prove"
R2 = "which init reads only as `f(url, init)` or `f.call(globalThis, url, init)`"
R3 = "uses `ItemsClient` as a value, so the fetch its instances are given is not known"
HANDS_ON = "may hand it another client"


def method_wrappers(scan: route_map.FrontendScan) -> dict[str, route_map.Wrapper]:
    return {f"{w.export}.{w.member}": w for w in scan.wrappers}


def client_scan(
    propose_tree: Callable[..., route_map.FrontendScan], items: str = CLIENT_TS, **files: str
) -> route_map.FrontendScan:
    return propose_tree({**CLIENT_FILES, "lib/items.ts": items, **files})


def assert_client_refused(
    propose_tree: Callable[..., route_map.FrontendScan],
    why: str,
    *changes: tuple[str, str],
    name: str = "ItemsClient.request",
    proven: tuple[str, ...] = (),
    **files: str,
) -> route_map.RefusedWrapper:
    control = client_scan(propose_tree)
    changed = client_scan(propose_tree, edit(CLIENT_TS, *changes), **files)
    assert control.refused_wrappers == ()
    assert "ItemsClient.request" in method_wrappers(control)
    assert set(method_wrappers(changed)) == set(proven)
    assert len(changed.wrappers) == len(proven)
    [refusal] = changed.refused_wrappers
    assert refusal.name == name, refusal
    assert why in refusal.why, refusal
    return refusal


def test_a_method_forwarding_to_an_injected_field_fetch_is_a_method_wrapper(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    scan = client_scan(propose_tree)
    assert scan.refused_wrappers == ()
    line = CLIENT_TS.splitlines().index(CLIENT_CALL)
    assert scan.wrappers == (
        route_map.Wrapper(
            "frontend/lib/items.ts", "ItemsClient", 0, 1, "GET", "", ("fetch",), line, 3, member="request"
        ),
    )


@pytest.mark.parametrize(
    "call",
    [
        'this.fetchImpl.call(undefined, url, { ...init, credentials: "same-origin" })',
        "this.fetchImpl.call(null, url, init)",
        'this.fetchImpl(url, { ...init, credentials: "same-origin" })',
    ],
)
def test_a_direct_call_and_other_this_arguments_are_proposed_too(
    propose_tree: Callable[..., route_map.FrontendScan], call: str
) -> None:
    scan = client_scan(propose_tree, edit(CLIENT_TS, (CLIENT_CALL, f"    return {call};")))
    assert scan.refused_wrappers == ()
    assert set(method_wrappers(scan)) == {"ItemsClient.request"}


def test_a_public_forwarder_is_the_outermost_method_wrapper(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    forwarder = "  async get(url: string) {\n    return this.request(url);\n  }\n"
    scan = client_scan(
        propose_tree, edit(CLIENT_TS, ("  private async request", forwarder + "  private async request"))
    )
    assert scan.refused_wrappers == ()
    wrappers = method_wrappers(scan)
    assert set(wrappers) == {"ItemsClient.request", "ItemsClient.get"}
    assert (wrappers["ItemsClient.get"].url_arg, wrappers["ItemsClient.get"].via) == (
        0,
        ("ItemsClient.request", "fetch"),
    )


FIELD_RULE = "calls `this.fetchImpl`, which may be fetch, but `fetchImpl` "


@pytest.mark.parametrize(
    ("why", "changes", "files"),
    [
        ("is set more than once", [(CLIENT_WRITE, CLIENT_WRITE + "\n    this.fetchImpl = fetch;")], {}),
        ("is neither readonly nor #private", [(CLIENT_FIELD, "  private fetchImpl: typeof fetch;")], {}),
        (
            "belongs to a class extended by Sub",
            [],
            {"lib/sub.ts": 'import { ItemsClient } from "./items";\nexport class Sub extends ItemsClient {}\n'},
        ),
        (
            "belongs to a class extended by Sub",
            [],
            {
                "lib/sub.ts": 'import { ItemsClient } from "./items";\ninterface Shape {}\n'
                "class Other implements Shape {}\nexport class Sub extends ItemsClient {}\n"
            },
        ),
        (
            "belongs to a class that extends another",
            [("export class ItemsClient {", "export class ItemsClient extends Base {")],
            {},
        ),
        (
            "belongs to a class that uses `this` other than as `this.name`",
            [(CLIENT_GET, '    const k = "request";\n    void this[k];\n' + CLIENT_GET)],
            {},
        ),
        (
            "belongs to a class that uses `this` other than as `this.name`",
            [(CLIENT_GET, "    void this.constructor;\n" + CLIENT_GET)],
            {},
        ),
        (
            "belongs to a class whose prototype is used",
            [],
            {"lib/proto.ts": 'import { ItemsClient } from "./items";\nexport const proto = ItemsClient.prototype;\n'},
        ),
        (
            "is used other than as a called function",
            [
                ("export class ItemsClient {", "declare function keep(f: unknown): void;\nexport class ItemsClient {"),
                (CLIENT_GET, "    keep(this.fetchImpl);\n" + CLIENT_GET),
            ],
            {},
        ),
        ("may be read before it is set", [(CLIENT_WRITE, "    this.load();\n" + CLIENT_WRITE)], {}),
    ],
    ids=[
        "second-write",
        "not-readonly",
        "subclass",
        "subclass-after-implements",
        "extends",
        "computed-this-key",
        "this-constructor",
        "prototype",
        "value-use",
        "read-before-set",
    ],
)
def test_a_field_the_class_may_not_keep_refuses_with_the_rule_it_breaks(
    propose_tree: Callable[..., route_map.FrontendScan], why: str, changes: list[tuple[str, str]], files: dict[str, Any]
) -> None:
    assert_client_refused(propose_tree, FIELD_RULE + why, *changes, **files)


def test_a_mutable_function_field_never_set_from_fetch_refuses_nothing(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    field = "  onChange: (url: string) => void = () => {};\n"
    call = "    this.onChange(id);\n"
    scan = client_scan(
        propose_tree, edit(CLIENT_TS, (CLIENT_FIELD, CLIENT_FIELD + "\n" + field), (CLIENT_GET, call + CLIENT_GET))
    )
    assert scan.refused_wrappers == ()
    assert set(method_wrappers(scan)) == {"ItemsClient.request"}


def test_a_mutable_function_field_set_from_fetch_that_is_called_refuses(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    field = "  onChange: (url: string) => unknown = fetch;\n"
    call = "    this.onChange(id);\n"
    refusal = assert_client_refused(
        propose_tree,
        "calls `this.onChange`, which may be fetch, but `onChange` is neither readonly nor #private",
        (CLIENT_FIELD, CLIENT_FIELD + "\n" + field),
        (CLIENT_GET, call + CLIENT_GET),
        name="ItemsClient.getItem",
        proven=("ItemsClient.request",),
    )
    assert not refusal.hand, "a hand entry would also hide the request this.request makes in getItem"
    assert "make `onChange` readonly or #private, then run init again" in refusal.why
    literal = assert_client_refused(
        propose_tree,
        "calls `this.onChange`, which may be fetch",
        (CLIENT_FIELD, CLIENT_FIELD + "\n" + field),
        (CLIENT_GET, '    this.onChange("/items");\n' + CLIENT_GET),
        name="ItemsClient.getItem",
        proven=("ItemsClient.request",),
    )
    assert not literal.hand, "a hand entry for getItem(id) would read its argument as the URL, which it is not"


@pytest.mark.parametrize(
    ("call", "hand"),
    [
        ("this.fetchImpl.call(url, globalThis, init)", False),
        ("this.fetchImpl.call(globalThis, url, init, extra)", True),
        ("this.fetchImpl.call(globalThis, ...[url, init])", False),
        ("this.fetchImpl.apply(globalThis, [url, init])", False),
        ("this.fetchImpl.bind(globalThis)(url, init)", False),
    ],
    ids=["url-as-this", "extra-argument", "spread", "apply", "bind"],
)
def test_a_call_of_the_injected_fetch_in_a_shape_init_does_not_read_refuses(
    propose_tree: Callable[..., route_map.FrontendScan], call: str, hand: bool
) -> None:
    callee = call.split("(", 1)[0]
    refusal = assert_client_refused(propose_tree, R2, (CLIENT_CALL, f"    return {call};"))
    assert f"calls `{callee}`" in refusal.why
    assert refusal.hand is hand, "a hand entry names the method only where its URL argument is a parameter it takes"


def test_a_non_test_new_that_gives_a_fetch_refuses(propose_tree: Callable[..., route_map.FrontendScan]) -> None:
    given = edit(CLIENT_MAKE, (CLIENT_NEW, CLIENT_NEW.replace("...options", "fetchImpl: custom")))
    assert_client_refused(propose_tree, HANDS_ON, **{"lib/make.ts": given})
    shorthand = edit(CLIENT_MAKE, (CLIENT_NEW, CLIENT_NEW.replace("...options", "fetchImpl")))
    assert_client_refused(propose_tree, HANDS_ON, **{"lib/make.ts": shorthand})


def test_a_non_test_new_that_hands_over_a_variable_refuses_but_a_const_object_without_fetch_does_not(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    variable = edit(CLIENT_MAKE, (CLIENT_NEW, CLIENT_NEW.replace("{ projectId, ...options }", "options")))
    assert_client_refused(propose_tree, HANDS_ON, **{"lib/make.ts": variable})
    spread = edit(CLIENT_MAKE, (CLIENT_OPTIONS, "const options = { fetchImpl: custom };"))
    assert_client_refused(propose_tree, HANDS_ON, **{"lib/make.ts": spread})
    spread_args = edit(CLIENT_MAKE, (CLIENT_NEW, CLIENT_NEW.replace("{ projectId, ...options }", "...[{ projectId }]")))
    assert_client_refused(propose_tree, HANDS_ON, **{"lib/make.ts": spread_args})


def test_a_constructor_that_hands_its_options_on_before_the_write_refuses(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    refusal = assert_client_refused(
        propose_tree, "passes `options` to `normalize`", (CLIENT_WRITE, "    normalize(options);\n" + CLIENT_WRITE)
    )
    assert refusal.why.endswith("which may hand it another client")
    assert refusal.line == 6
    assert_client_refused(
        propose_tree,
        "assigns to a member of `options`",
        (CLIENT_WRITE, "    options.fetchImpl = custom;\n" + CLIENT_WRITE),
    )
    assert_client_refused(
        propose_tree, "uses `options`", (CLIENT_WRITE, "    const { fetchImpl } = options;\n" + CLIENT_WRITE)
    )


def test_a_constructor_parameter_default_that_sets_a_fetch_refuses(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    default = ' = { projectId: "p", fetchImpl: custom }'
    assert_client_refused(
        propose_tree,
        GENERIC_REFUSAL,
        (CLIENT_CTOR, CLIENT_CTOR.replace(" }) {", " }" + default + ") {")),
        (CLIENT_FIELD, "declare const custom: typeof fetch;\n" + CLIENT_FIELD),
    )


def test_a_parameter_property_default_of_fetch_refuses_with_the_generic_text(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    assert_client_refused(
        propose_tree,
        GENERIC_REFUSAL,
        (CLIENT_FIELD, ""),
        (CLIENT_WRITE, ""),
        (CLIENT_CTOR, CLIENT_CTOR.replace(") {", ", private readonly fetchImpl = fetch) {")),
    )


def test_a_use_of_the_class_as_a_value_refuses_at_the_use(propose_tree: Callable[..., route_map.FrontendScan]) -> None:
    for use in (
        "export const registry = [ItemsClient];",
        "export const bound = ItemsClient.bind(null, {});",
        "export const C = ItemsClient;",
    ):
        refusal = assert_client_refused(
            propose_tree, R3, **{"lib/registry.ts": f'import {{ ItemsClient }} from "./items";\n{use}\n'}
        )
        assert (refusal.file, refusal.line) == ("frontend/lib/registry.ts", 2)


# A use is looked for by the source text first: an escape spells a name the text does not, and the place of a name after
# characters of more than one byte must still be found.
@pytest.mark.parametrize(
    "use",
    [
        r"export const C = \u0049temsClient;",
        r"export const C = ItemsClien\u0074;",
        r"export const C = Items\u{43}lient;",
        'const \u00e9 = "\U0001f600"; export const C = [\u00e9, ItemsClient];',
        r"export const C = /* \u */ ItemsClient;",
    ],
    ids=["escaped-first", "escaped-last", "escaped-braces", "after-wide-characters", "after-a-comment"],
)
def test_a_use_of_the_class_is_found_however_its_name_is_written(
    propose_tree: Callable[..., route_map.FrontendScan], use: str
) -> None:
    refusal = assert_client_refused(
        propose_tree, R3, **{"lib/registry.ts": f'import {{ ItemsClient }} from "./items";\n{use}\n'}
    )
    assert (refusal.file, refusal.line) == ("frontend/lib/registry.ts", 2)


def test_a_type_position_an_instanceof_a_static_member_and_a_reexport_use_the_class_without_refusing(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    uses = """\
import { ItemsClient } from "./items";
export { ItemsClient as Items } from "./items";
export type Handle = ItemsClient | null;
export const is = (x: unknown) => x instanceof ItemsClient;
export const make = (projectId: string) => ItemsClient.create(projectId);
export const typed = (c: ItemsClient) => c;
"""
    create = "  static create(projectId: string) {\n    return new ItemsClient({ projectId });\n  }\n"
    scan = client_scan(propose_tree, edit(CLIENT_TS, (CLIENT_FIELD, create + CLIENT_FIELD)), **{"lib/uses.ts": uses})
    assert scan.refused_wrappers == ()
    assert set(method_wrappers(scan)) == {"ItemsClient.request"}


def test_a_static_member_that_builds_the_class_from_a_parameter_refuses(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    create = "  static create(o: { projectId: string }) {\n    return new this(o);\n  }\n"
    assert_client_refused(propose_tree, HANDS_ON, (CLIENT_FIELD, create + CLIENT_FIELD))
    assert_client_refused(propose_tree, R3, (CLIENT_FIELD, "  static self = this;\n" + CLIENT_FIELD))
    literal = "  static create(projectId: string) {\n    return new this({ projectId });\n  }\n"
    scan = client_scan(propose_tree, edit(CLIENT_TS, (CLIENT_FIELD, literal + CLIENT_FIELD)))
    assert scan.refused_wrappers == ()
    assert set(method_wrappers(scan)) == {"ItemsClient.request"}


def test_an_injected_fetch_whose_url_starts_with_a_this_field_refuses_naming_the_method_client(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    why = "builds its URL from `this.base`, which init cannot read"
    nameable = why + "; a `method` client with `base_path` can name it"
    base = (CLIENT_FIELD, CLIENT_FIELD + '\n  private base = "/api";')
    refusal = assert_client_refused(
        propose_tree,
        nameable,
        base,
        (CLIENT_CALL, "    return this.fetchImpl.call(globalThis, `${this.base}${url}`, init);"),
    )
    assert refusal.hand
    assert refusal.entry == route_map.MethodEntry("ItemsClient", "request", 0, 1, "GET", "this.base")
    posting = assert_client_refused(
        propose_tree,
        why,
        base,
        ("private async request(url: string, init?: RequestInit)", "private async request(url: string, body: unknown)"),
        (CLIENT_CALL, '    return this.fetchImpl.call(globalThis, `${this.base}${url}`, { method: "POST", body });'),
    )
    assert not posting.hand, "a hand entry would read body as the init, and the calls as GET"
    assert posting.entry is None, "a hand entry would read body as the init, and the calls as GET"
    assert posting.why == why, "a hand entry would read body as the init, and the calls as GET"
    defaulted = assert_client_refused(
        propose_tree,
        why,
        base,
        ("init?: RequestInit)", 'init: RequestInit = { method: "POST" })'),
        (CLIENT_CALL, "    return this.fetchImpl.call(globalThis, `${this.base}${url}`, init);"),
    )
    assert not defaulted.hand, "the default of the init may set the method"
    assert defaulted.entry is None, "the default of the init may set the method"
    assert defaulted.why == why, "the default of the init may set the method"
    literal = assert_client_refused(
        propose_tree,
        why,
        base,
        (CLIENT_CALL, "    return this.fetchImpl.call(globalThis, `${this.base}/items`, init);"),
    )
    assert not literal.hand, "no parameter of request(url) is the URL"
    assert literal.entry is None, "no parameter of request(url) is the URL"
    assert literal.why == why, "no parameter of request(url) is the URL"


CLIENT_BASE = """\
export class BaseClient {
  private readonly fetchImpl: typeof fetch;
  constructor(private readonly base: string) {
    this.fetchImpl = fetch;
  }
  async response(path: string) {
    return this.fetchImpl.call(globalThis, `${this.base}${path}`);
  }
}
"""


def test_a_proven_method_wrapper_is_kept_beside_the_refusal_of_another_function(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    control = client_scan(propose_tree)
    changed = client_scan(propose_tree, **{"lib/base.ts": CLIENT_BASE})
    assert control.refused_wrappers == ()
    assert set(method_wrappers(control)) == {"ItemsClient.request"}
    assert set(method_wrappers(changed)) == {"ItemsClient.request"}
    [refusal] = changed.refused_wrappers
    assert (refusal.name, refusal.hand) == ("BaseClient.response", True)


def test_a_wrapper_that_goes_through_a_refused_wrapper_is_not_proven_but_an_unrelated_one_is(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    forwarder = "  async get(url: string) {\n    return this.request(url);\n  }\n"
    items = edit(CLIENT_TS, ("  private async request", forwarder + "  private async request"))
    control = client_scan(propose_tree, items, **{"lib/api.ts": EXAMPLE_ONE})
    assert sorted((w.export, w.member or "") for w in control.wrappers) == [
        ("ItemsClient", "get"),
        ("ItemsClient", "request"),
        ("apiFetch", ""),
    ]
    given = edit(CLIENT_MAKE, (CLIENT_NEW, CLIENT_NEW.replace("...options", "fetchImpl: custom")))
    changed = client_scan(propose_tree, items, **{"lib/api.ts": EXAMPLE_ONE, "lib/make.ts": given})
    assert [w.export for w in changed.wrappers] == ["apiFetch"]
    assert {r.name for r in changed.refused_wrappers} == {"ItemsClient.request"}


def test_the_inner_wrapper_of_a_refused_outer_wrapper_is_not_proven(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    # apiRequest is proven by the `deps` its caller apiJson passes on; a call that hands apiJson a fetch refuses
    # apiJson, which leaves nothing that proves apiRequest.
    files = {"lib/deps.ts": DEPS_TS, "lib/api.ts": INJECTED_API}
    injecting = 'import { apiJson } from "./api";\nexport const x = () => apiJson("/x", {}, { fetch: fetch });\n'
    control = propose_tree(files)
    changed = propose_tree({**files, "lib/x.ts": injecting})
    assert sorted(w.export for w in control.wrappers) == ["apiJson", "apiRequest"]
    assert changed.wrappers == ()
    assert [r.name for r in changed.refused_wrappers] == ["apiJson"]


def test_a_spread_into_the_constructor_options_is_named_as_what_may_pass_the_fetch(
    propose_tree: Callable[..., route_map.FrontendScan],
) -> None:
    typed = edit(
        CLIENT_MAKE,
        (CLIENT_OPTIONS, "declare const options: { retries: number };"),
    )
    refusal = assert_client_refused(
        propose_tree,
        "whose spread `...options` (line 4) may pass `fetchImpl`, which may hand it another client",
        **{"lib/make.ts": typed},
    )
    assert refusal.hand
    explicit = edit(typed, (CLIENT_NEW, CLIENT_NEW.replace("...options", "...options, fetchImpl: custom")))
    later = assert_client_refused(propose_tree, HANDS_ON, **{"lib/make.ts": explicit})
    assert "whose spread" not in later.why, "the property after the spread is what passes the fetch"


ITEMS_SPEC = ClientSpec(
    kind="method", module="frontend/lib/items.ts", export="ItemsClient", member="request", url_arg=0, init_arg=1
)
ITEMS_FRONTEND = replace(FRONTEND, clients=(ITEMS_SPEC,))
ITEMS_TS = """\
export class ItemsClient {
  async createItem() {
    return this.request("/projects/p/items", { method: "POST" });
  }
  async listItems() {
    return this.request("/projects/p/items");
  }
  async request(url: string, init?: RequestInit) {
    return fetch(url, init);
  }
}
"""
UNTYPED_USE_TS = 'export const probe = (x: unknown) => (x as any).request("/x");\n'
PRIVATE_REQUEST = ("  async request(", "  private async request(")


def items_tree(items: str = ITEMS_TS, **files: str) -> dict[str, str]:
    return {"tsconfig.json": TSCONFIG, "lib/items.ts": items, "app/use.ts": UNTYPED_USE_TS, **files}


def unparsed(scan: Scan, reason: str) -> list[Problem]:
    return [p for p in scan.kinds("unparsed_frontend_callsite") if f"({reason})" in p.message]


def test_calls_of_a_method_inside_its_class_are_rows(scan_tree: Callable[..., Scan]) -> None:
    scan = scan_tree(items_tree(), ITEMS_FRONTEND)
    rows = sorted((c["line"], c["kind"], c["client"], c["method"], c["function"]) for c in scan.calls)
    assert rows == [
        (3, "method", "ItemsClient.request", "POST", "createItem"),
        (6, "method", "ItemsClient.request", "GET", "listItems"),
    ]
    assert scan.paths("lib/items.ts", 3) == ["/projects/p/items"]


def test_a_public_method_called_on_a_typed_instance_is_read_there(scan_tree: Callable[..., Scan]) -> None:
    use = (
        'import { ItemsClient } from "../lib/items";\n'
        'export const load = (c: ItemsClient) => c.request("/projects/p/items", { method: "PUT" });\n'
    )
    scan = scan_tree(items_tree(**{"app/typed.ts": use}), ITEMS_FRONTEND)
    row = scan.one("app/typed.ts", 2)
    assert (row["kind"], row["client"], row["method"], row["function"]) == (
        "method",
        "ItemsClient.request",
        "PUT",
        "load",
    )


def test_an_untyped_call_of_a_member_is_a_diagnostic_also_when_the_member_is_private(
    scan_tree: Callable[..., Scan],
) -> None:
    public = scan_tree(items_tree(), ITEMS_FRONTEND)
    private = scan_tree(items_tree(ITEMS_TS.replace(*PRIVATE_REQUEST)), ITEMS_FRONTEND)
    assert [p.file for p in unparsed(public, "client_not_resolved")] == ["frontend/app/use.ts"]
    assert [p.file for p in unparsed(private, "client_not_resolved")] == ["frontend/app/use.ts"]
    assert len(public.calls) == len(private.calls) == 2


def test_an_uncalled_untyped_reference_follows_the_same_rule(scan_tree: Callable[..., Scan]) -> None:
    use = "export const probe = (x: unknown) => [1].map((x as any).request);\n"
    public = scan_tree(items_tree(**{"app/use.ts": use}), ITEMS_FRONTEND)
    private = scan_tree(items_tree(ITEMS_TS.replace(*PRIVATE_REQUEST), **{"app/use.ts": use}), ITEMS_FRONTEND)
    assert [p.file for p in unparsed(public, "client_not_resolved")] == ["frontend/app/use.ts"]
    assert [p.file for p in unparsed(private, "client_not_resolved")] == ["frontend/app/use.ts"]


def test_an_index_signature_whose_values_are_not_callable_is_no_client_call(scan_tree: Callable[..., Scan]) -> None:
    header = "interface Counts { [k: string]: number }\ninterface Loose { [k: string]: any }\n"
    uses = {"counts": '(m: Counts) => m.request("/x")', "loose": '(m: Loose) => m.request("/x")'}
    for source_ts in (ITEMS_TS, ITEMS_TS.replace(*PRIVATE_REQUEST)):
        results = {}
        for name, use in uses.items():
            source = f"{header}export const probe = {use};\n"
            scan = scan_tree(items_tree(source_ts, **{"app/use.ts": source}), ITEMS_FRONTEND)
            results[name] = [p.file for p in unparsed(scan, "client_not_resolved")]
        assert results == {"counts": [], "loose": ["frontend/app/use.ts"]}


def test_a_private_member_called_through_any_or_a_type_with_an_index_signature_is_a_diagnostic(
    scan_tree: Callable[..., Scan],
) -> None:
    uses = {
        "any": '(x: any) => x.request("/x")',
        "registry": '(reg: Registry) => reg.request("/x")',
        "union": '(reg: Other | Registry) => reg.request("/x")',
        "intersection": '(reg: Other & Registry) => reg["request"]("/x")',
    }
    header = "interface Registry { [k: string]: any }\nclass Other { other() {} }\n"
    for name, use in uses.items():
        source = f"{header}export const probe = {use};\n"
        scan = scan_tree(items_tree(ITEMS_TS.replace(*PRIVATE_REQUEST), **{"app/use.ts": source}), ITEMS_FRONTEND)
        assert [p.file for p in unparsed(scan, "client_not_resolved")] == ["frontend/app/use.ts"], name


def test_a_private_member_called_on_a_known_type_without_it_is_another_objects(scan_tree: Callable[..., Scan]) -> None:
    use = 'class Other { other() {} }\nexport const probe = (o: Other) => o.request("/x");\n'
    scan = scan_tree(items_tree(ITEMS_TS.replace(*PRIVATE_REQUEST), **{"app/use.ts": use}), ITEMS_FRONTEND)
    assert scan.kinds("unparsed_frontend_callsite") == []


def test_an_untyped_call_of_another_name_is_not_the_hash_private_clients(scan_tree: Callable[..., Scan]) -> None:
    scan = scan_tree(items_tree(HASH_TS), replace(FRONTEND, clients=(HASH_SPEC,)))
    assert scan.kinds("unparsed_frontend_callsite") == []


PRIVATE_GET_TS = """\
export class ItemsClient {
  async listItems() {
    return this.get("/projects/p/items");
  }
  private async get(url: string, init?: RequestInit) {
    return fetch(url, init);
  }
}
"""
PLATFORM_USES_TS = """\
export const fromQuery = (q: string) => new URLSearchParams(q).get("x");
export async function fromHeaders() {
  const res = await fetch("/a");
  return res.headers.get("x");
}
export const fromMap = (k: string) => new Map<string, string>().get(k);
export const cast = (x: unknown) => (x as any).get("/x");
"""


def test_a_platform_value_calls_a_private_member_name_without_a_diagnostic(scan_tree: Callable[..., Scan]) -> None:
    spec = replace(ITEMS_SPEC, member="get")
    scan = scan_tree(items_tree(PRIVATE_GET_TS, **{"app/use.ts": PLATFORM_USES_TS}), replace(FRONTEND, clients=(spec,)))
    assert [(p.file, p.line) for p in unparsed(scan, "client_not_resolved")] == [("frontend/app/use.ts", 7)]


UNKNOWN_PLATFORM_USES_TS = """\
export const boxed = (x: unknown) => Object(x).get("/c");
export async function awaited() {
  return (await new Promise<any>((resolve) => resolve(1))).get("/d");
}
export async function awaitedResponse() {
  const res = await new Promise<Response>((resolve) => resolve(new Response()));
  return res.headers.get("x");
}
"""


def test_a_value_made_by_object_or_an_awaited_promise_of_any_is_not_a_platform_value(
    scan_tree: Callable[..., Scan],
) -> None:
    spec = replace(ITEMS_SPEC, member="get")
    tree = items_tree(PRIVATE_GET_TS, **{"app/use.ts": UNKNOWN_PLATFORM_USES_TS})
    scan = scan_tree(tree, replace(FRONTEND, clients=(spec,)))
    assert [(p.file, p.line) for p in unparsed(scan, "client_not_resolved")] == [
        ("frontend/app/use.ts", 1),
        ("frontend/app/use.ts", 3),
    ]


HASH_SPEC = replace(ITEMS_SPEC, member="#request")
HASH_TS = ITEMS_TS.replace("this.request(", "this.#request(").replace("  async request(", "  async #request(")


def test_a_hash_private_method_is_a_client(scan_tree: Callable[..., Scan]) -> None:
    scan = scan_tree(items_tree(HASH_TS), replace(FRONTEND, clients=(HASH_SPEC,)))
    assert sorted((c["line"], c["client"], c["method"]) for c in scan.calls) == [
        (3, "ItemsClient.#request", "POST"),
        (6, "ItemsClient.#request", "GET"),
    ]
    assert scan.kinds("unparsed_frontend_callsite") == []


def test_an_uncalled_hash_private_method_is_a_reference_diagnostic(scan_tree: Callable[..., Scan]) -> None:
    called = scan_tree(items_tree(HASH_TS), replace(FRONTEND, clients=(HASH_SPEC,)))
    items = HASH_TS.replace('return this.#request("/projects/p/items");', "return [1].map(this.#request);")
    uncalled = scan_tree(items_tree(items), replace(FRONTEND, clients=(HASH_SPEC,)))
    assert unparsed(called, "client_reference_not_called") == []
    assert [p.line for p in unparsed(uncalled, "client_reference_not_called")] == [6]


def test_a_configured_class_or_member_that_is_not_declared_is_a_diagnostic(scan_tree: Callable[..., Scan]) -> None:
    control = scan_tree(items_tree(), ITEMS_FRONTEND)
    member = scan_tree(items_tree(), replace(FRONTEND, clients=(replace(ITEMS_SPEC, member="nope"),)))
    klass = scan_tree(items_tree(), replace(FRONTEND, clients=(replace(ITEMS_SPEC, export="Missing"),)))
    assert control.kinds("frontend_client_module_missing") == []
    assert [p.message for p in member.kinds("frontend_client_module_missing")] == [
        "frontend/lib/items.ts: client ItemsClient.nope is not declared in the module, so its calls were not found"
    ]
    assert [p.message for p in klass.kinds("frontend_client_module_missing")] == [
        "frontend/lib/items.ts: client Missing is not declared in the module, so its calls were not found"
    ]
    assert len(control.calls) == 2
    assert member.calls == []
    assert klass.calls == []


def test_a_function_is_not_a_class_for_a_method_client(scan_tree: Callable[..., Scan]) -> None:
    control = scan_tree(items_tree(), ITEMS_FRONTEND)
    scan = scan_tree(items_tree("export function ItemsClient() {}\n"), ITEMS_FRONTEND)
    assert control.kinds("frontend_client_module_missing") == []
    assert [p.message for p in scan.kinds("frontend_client_module_missing")] == [
        "frontend/lib/items.ts: client ItemsClient is not declared in the module, so its calls were not found"
    ]


GET_AND_REQUEST_TS = """\
export class ItemsClient {
  async listItems() {
    return this.get("/projects/p/items");
  }
  async get(url: string, init?: RequestInit) {
    return this.request(url, init);
  }
  async request(url: string, init?: RequestInit) {
    return fetch(url, init);
  }
}
"""


def test_a_configured_method_forwarding_to_another_makes_the_inner_call_its_own_request(
    scan_tree: Callable[..., Scan],
) -> None:
    both = replace(FRONTEND, clients=(replace(ITEMS_SPEC, member="get"), ITEMS_SPEC))
    scan = scan_tree(items_tree(GET_AND_REQUEST_TS), both)
    assert [(c["line"], c["client"]) for c in scan.calls] == [(3, "ItemsClient.get")]
    only_request = scan_tree(items_tree(GET_AND_REQUEST_TS), ITEMS_FRONTEND)
    assert [c["line"] for c in only_request.calls] == []
    unread = [p for p in only_request.kinds("unresolved_frontend_path") if "(url_not_static)" in p.message]
    assert [p.line for p in unread] == [6]


def test_a_class_with_a_static_and_an_instance_member_of_the_name_is_ambiguous(scan_tree: Callable[..., Scan]) -> None:
    control = scan_tree(items_tree(), ITEMS_FRONTEND)
    static_too = ITEMS_TS.replace("  async request(", "  static async request(url: string) {}\n  async request(")
    scan = scan_tree(items_tree(static_too), ITEMS_FRONTEND)
    assert len(control.calls) == 2
    assert unparsed(control, "client_ambiguous") == []
    assert scan.calls == []
    [problem] = unparsed(scan, "client_ambiguous")
    assert (problem.file, problem.step) == ("frontend/lib/items.ts", "resolve client")
    assert "declares both a static and an instance member" in problem.message


SUBCLASS_TS = """\
import { ItemsClient as Base } from "../lib/items";
export class Sub extends Base {
  async request(url: string, init?: RequestInit) {
    return fetch("/other" + url, init);
  }
}
"""


def test_a_subclass_of_a_method_client_refuses_its_calls(scan_tree: Callable[..., Scan]) -> None:
    control = scan_tree(items_tree(), ITEMS_FRONTEND)
    scan = scan_tree(items_tree(**{"app/sub.ts": SUBCLASS_TS}), ITEMS_FRONTEND)
    assert len(control.calls) == 2
    assert unparsed(control, "client_subclassed") == []
    assert scan.calls == []
    [problem] = unparsed(scan, "client_subclassed")
    assert (problem.file, problem.line, problem.step) == ("frontend/app/sub.ts", 2, "resolve client")
    assert "ItemsClient.request" in problem.message
    assert "a subclass may change the requests it makes" in problem.message


INDIRECT_SUBCLASSES = {
    "alias": (
        'import { ItemsClient } from "../lib/items";\nconst Base = ItemsClient;\nexport class Sub extends Base {}\n',
        [3],
    ),
    "chain": (
        (
            'import { ItemsClient } from "../lib/items";\nconst One = ItemsClient;\nconst Two = One;\n'
            "export class Sub extends Two {}\n"
        ),
        [4],
    ),
    "mixin": (
        (
            'import { ItemsClient } from "../lib/items";\ndeclare function mixin<T>(base: T): T;\n'
            "const Mixed = mixin(ItemsClient);\nexport class Sub extends Mixed {}\n"
        ),
        [3, 4],
    ),
}


def reported(scan: Scan) -> list[tuple[str, int | None]]:
    return sorted((p.file or "", p.line) for p in unparsed(scan, "client_subclassed"))


@pytest.mark.parametrize(("sub", "lines"), INDIRECT_SUBCLASSES.values(), ids=INDIRECT_SUBCLASSES)
def test_a_subclass_through_a_const_refuses_the_client(
    scan_tree: Callable[..., Scan], sub: str, lines: list[int]
) -> None:
    control = scan_tree(items_tree(), ITEMS_FRONTEND)
    scan = scan_tree(items_tree(**{"app/sub.ts": sub}), ITEMS_FRONTEND)
    assert len(control.calls) == 2
    assert unparsed(control, "client_subclassed") == []
    assert scan.calls == []
    assert reported(scan) == [("frontend/app/sub.ts", n) for n in lines]


def test_a_type_argument_of_a_base_class_is_not_a_subclass(scan_tree: Callable[..., Scan]) -> None:
    store = (
        'import { ItemsClient } from "../lib/items";\ndeclare class Store<T> {}\n'
        "export class ItemStore extends Store<ItemsClient> {}\n"
    )
    scan = scan_tree(items_tree(**{"app/store.ts": store}), ITEMS_FRONTEND)
    assert len(scan.calls) == 2
    assert unparsed(scan, "client_subclassed") == []


OVERRIDE = '    async request(url: string, init?: RequestInit) {\n      return fetch("/other" + url, init);\n    }\n'
OPAQUE_SUBCLASSES = {
    "mixin": (
        "export function withLog(Base: typeof ItemsClient) {\n  return class extends Base {\n" + OVERRIDE + "  };\n}\n"
        "const Logged = withLog(ItemsClient);\nexport const logged = new Logged();\n"
    ),
    "function_base": "function base() {\n  return ItemsClient;\n}\nexport class Sub extends base() {}\n",
    "let": "class Other {}\nlet Base: typeof Other = Other;\nBase = ItemsClient;\nexport class Sub extends Base {}\n",
}
IMPORT_ITEMS = 'import { ItemsClient } from "{items}";\n'
REGISTRY = "export const registry: unknown[] = [];\nregistry.push(ItemsClient);\n"
OPAQUE_ELSEWHERE = "export function wrap(Base: any) {\n  return class extends Base {};\n}\n"
PACKAGE_BASES = (
    'import React from "react";\nexport class View extends React.Component {}\nexport class Failure extends Error {}\n'
)


def sub_file(body: str, items: str) -> str:
    return IMPORT_ITEMS.replace("{items}", items) + body


@pytest.mark.parametrize("body", OPAQUE_SUBCLASSES.values(), ids=OPAQUE_SUBCLASSES)
def test_a_subclass_through_an_opaque_base_refuses_the_client(scan_tree: Callable[..., Scan], body: str) -> None:
    control = scan_tree(items_tree(), ITEMS_FRONTEND)
    scan = scan_tree(items_tree(**{"app/sub.ts": sub_file(body, "../lib/items")}), ITEMS_FRONTEND)
    assert len(control.calls) == 2
    assert unparsed(control, "client_subclassed") == []
    assert scan.calls == []
    assert {p.file for p in unparsed(scan, "client_subclassed")} == {"frontend/app/sub.ts"}


@pytest.mark.parametrize("body", OPAQUE_SUBCLASSES.values(), ids=OPAQUE_SUBCLASSES)
def test_a_subclass_through_an_opaque_base_refuses_the_field_client(scan_tree: Callable[..., Scan], body: str) -> None:
    control = scan_tree(items_tree(FIELDS_TS), ITEMS_FRONTEND)
    changed = scan_tree(items_tree(FIELDS_TS, **{"lib/sub.ts": sub_file(body, "./items")}), ITEMS_FRONTEND)
    assert field_rows(control)
    assert unparsed(control, "client_subclassed") == []
    assert changed.calls == []
    assert {p.file for p in unparsed(changed, "client_subclassed")} == {"frontend/lib/sub.ts"}


def test_a_value_use_of_a_client_without_an_opaque_base_keeps_the_rows(scan_tree: Callable[..., Scan]) -> None:
    registry = sub_file(REGISTRY, "../lib/items")
    files = {
        "app/registry.ts": registry,
        "app/views.ts": PACKAGE_BASES,
        "package.json": json.dumps({"dependencies": {"react": "^19.0.0"}}),
    }
    scan = scan_tree(items_tree(**files), ITEMS_FRONTEND)
    assert len(scan.calls) == 2
    assert unparsed(scan, "client_subclassed") == []


BASE_URL_TSCONFIG = json.dumps({"compilerOptions": {"module": "esnext", "moduleResolution": "bundler", "baseUrl": "."}})


def test_a_declared_package_stays_a_package_when_a_base_url_is_the_only_mapping(scan_tree: Callable[..., Scan]) -> None:
    manifest = json.dumps({"dependencies": {"react": "^19.0.0", "lodash": "^4.0.0"}})
    files = {
        "tsconfig.json": BASE_URL_TSCONFIG,
        "package.json": manifest,
        "app/views.ts": PACKAGE_BASES,
        "app/get.ts": 'import { request } from "lodash";\nexport const probe = () => request("/x");\n',
    }
    scan = scan_tree(items_tree(**files), ITEMS_FRONTEND)
    assert len(scan.calls) == 2
    assert unparsed(scan, "client_subclassed") == []
    assert [f for f, _ in not_resolved(scan) if f != "frontend/app/use.ts"] == []


GLOBAL_ASSIGN = "(globalThis as any).ClientBase = ItemsClient;\n"
GLOBAL_SUB = "export class Sub extends ClientBase {\n" + OVERRIDE.replace("    ", "  ", 1) + "}\n"


@pytest.mark.parametrize(
    "base", ["Error", "TypeError", "HTMLElement", "HTMLInputElement", "Array<string>", "Map<string, string>"]
)
def test_a_standard_global_base_beside_a_value_use_of_a_client_keeps_the_rows(
    scan_tree: Callable[..., Scan], base: str
) -> None:
    files = {
        "app/registry.ts": sub_file(REGISTRY, "../lib/items"),
        "app/failure.ts": f"export class Failure extends {base} {{}}\n",
    }
    scan = scan_tree(items_tree(**files), ITEMS_FRONTEND)
    assert len(scan.calls) == 2
    assert unparsed(scan, "client_subclassed") == []


def test_an_html_looking_base_that_lib_dom_does_not_declare_is_opaque(scan_tree: Callable[..., Scan]) -> None:
    files = {
        "app/registry.ts": sub_file(REGISTRY, "../lib/items"),
        "app/failure.ts": "export class Failure extends HTMLMadeUpElement {}\n",
    }
    scan = scan_tree(items_tree(**files), ITEMS_FRONTEND)
    assert scan.calls == []
    assert reported(scan) == [("frontend/app/registry.ts", 3)]


def test_the_html_element_list_is_the_one_lib_dom_declares(typescript_toolchain: ts_bridge.Toolchain) -> None:
    assert typescript_toolchain.typescript_dir is not None
    libs = list(typescript_toolchain.typescript_dir.parent.glob("@typescript/*/lib/lib.dom.d.ts"))
    assert libs, f"no lib.dom.d.ts under {typescript_toolchain.typescript_dir.parent}"
    declared = set(re.findall(r"^declare var (HTML\w*Element):", libs[0].read_text(), re.MULTILINE))
    source = (Path(__file__).resolve().parent.parent / "src/stack_intel/ts/routes.cjs").read_text()
    literal = re.search(r"const HTML_ELEMENTS = new Set\(\[(.*?)\]\)", source, re.DOTALL)
    assert literal, "routes.cjs has no HTML_ELEMENTS set"
    assert set(re.findall(r'"(HTML\w*Element)"', literal.group(1))) == declared


def test_a_base_declared_nowhere_is_opaque(scan_tree: Callable[..., Scan]) -> None:
    files = {"app/assign.ts": sub_file(GLOBAL_ASSIGN, "../lib/items"), "app/sub.ts": GLOBAL_SUB}
    scan = scan_tree(items_tree(**files), ITEMS_FRONTEND)
    assert scan.calls == []
    assert reported(scan) == [("frontend/app/assign.ts", 2)]


@pytest.mark.parametrize(
    ("specifier", "declared", "opaque"),
    [
        ("@/lib/missing-base", True, True),
        ("missing-package", True, False),
        ("missing-package", False, True),
        ("./missing-base", True, True),
    ],
)
def test_an_unresolved_import_is_a_package_only_when_declared_and_no_paths_pattern_or_relative_path_names_it(
    scan_tree: Callable[..., Scan], specifier: str, declared: bool, opaque: bool
) -> None:
    base = f'import {{ Base }} from "{specifier}";\nexport class Sub extends Base {{}}\n'
    files = {"app/registry.ts": sub_file(REGISTRY, "../lib/items"), "app/sub.ts": base}
    if declared:
        files["package.json"] = json.dumps({"dependencies": {"missing-package": "^1.0.0"}})
    scan = scan_tree(items_tree(**files), ITEMS_FRONTEND)
    assert (scan.calls == []) is opaque
    assert (reported(scan) == [("frontend/app/registry.ts", 3)]) is opaque


def _import_use(scan_tree: Callable[..., Scan], specifier: str, **manifests: str) -> Scan:
    use = f'import {{ apiJson }} from "{specifier}";\nexport const e = () => apiJson("/external");\n'
    return scan_tree(base_tree(**{"app/use.ts": use, **manifests}))


def _use_problems(scan: Scan) -> list[str]:
    return [p.kind for p in scan.problems if p.file == "frontend/app/use.ts"]


def _manifest(**dependencies: str) -> str:
    return json.dumps({"dependencies": dependencies})


def test_a_client_name_imported_from_an_undeclared_specifier_is_not_resolved(scan_tree: Callable[..., Scan]) -> None:
    scan = _import_use(scan_tree, "ui-kit")
    assert scan.at("app/use.ts", 2) == []
    assert _use_problems(scan) == ["unparsed_frontend_callsite"]
    [problem] = [p for p in scan.problems if p.file == "frontend/app/use.ts"]
    assert "(client_not_resolved)" in problem.message


@pytest.mark.parametrize(
    "manifests",
    [
        {"package.json": _manifest(**{"ui-kit": "^1.0.0"})},
        {"../package.json": _manifest(**{"ui-kit": "^1.0.0"})},
        {"package.json": json.dumps({"devDependencies": {"ui-kit": "^1.0.0"}})},
    ],
)
def test_a_client_name_imported_from_a_declared_package_is_never_a_client(
    scan_tree: Callable[..., Scan], manifests: dict[str, str]
) -> None:
    scan = _import_use(scan_tree, "ui-kit", **manifests)
    assert scan.at("app/use.ts", 2) == []
    assert _use_problems(scan) == []


@pytest.mark.parametrize(
    "manifests",
    [
        {"package.json": _manifest(**{"ui-kit": "workspace:*"})},
        {"package.json": _manifest(**{"ui-kit": "file:../ui-kit"})},
        {
            "package.json": _manifest(**{"ui-kit": "^1.0.0"}),
            "../packages/ui-kit/package.json": json.dumps({"name": "ui-kit"}),
        },
    ],
)
def test_a_workspace_or_local_dependency_is_not_a_package(
    scan_tree: Callable[..., Scan], manifests: dict[str, str]
) -> None:
    scan = _import_use(scan_tree, "ui-kit", **manifests)
    assert scan.at("app/use.ts", 2) == []
    assert _use_problems(scan) == ["unparsed_frontend_callsite"]


def test_only_a_node_specifier_is_a_built_in(scan_tree: Callable[..., Scan]) -> None:
    assert _use_problems(_import_use(scan_tree, "node:fs")) == []
    assert _use_problems(_import_use(scan_tree, "events")) == ["unparsed_frontend_callsite"]
    declared = _import_use(scan_tree, "events", **{"package.json": _manifest(events="^3.0.0")})
    assert _use_problems(declared) == []


def test_a_jsx_component_imported_from_an_undeclared_specifier_is_an_untied_site(
    scan_tree: Callable[..., Scan],
) -> None:
    button = _DL + "export function Btn({ path }: { path: string }) {\n" + _CLICK + "}\n"
    site = 'import { Btn } from "ui-kit";\nexport const S = () => <Btn path="/x" />;\n'
    tree = {"components/Btn.tsx": button, "app/site.tsx": site}
    undeclared = scan_tree(base_tree(**tree))
    declared = scan_tree(base_tree(**tree, **{"package.json": _manifest(**{"ui-kit": "^1.0.0"})}))
    assert [p.line for p in undeclared.kinds("unresolved_prop_value")] == [2]
    assert declared.kinds("unresolved_prop_value") == []


def test_a_value_use_of_a_client_beside_an_opaque_base_refuses_it(scan_tree: Callable[..., Scan]) -> None:
    registry = sub_file(REGISTRY, "../lib/items")
    files = {"app/registry.ts": registry, "app/wrap.ts": OPAQUE_ELSEWHERE}
    scan = scan_tree(items_tree(**files), ITEMS_FRONTEND)
    assert scan.calls == []
    [problem] = unparsed(scan, "client_subclassed")
    assert (problem.file, problem.line) == ("frontend/app/registry.ts", 3)
    fields = scan_tree(
        items_tree(FIELDS_TS, **{"lib/registry.ts": sub_file(REGISTRY, "./items"), "lib/wrap.ts": OPAQUE_ELSEWHERE}),
        ITEMS_FRONTEND,
    )
    assert fields.calls == []


@pytest.mark.parametrize(
    "body",
    [
        "export const used = new ItemsClient();\n",
        "export type Ctor = typeof ItemsClient;\n",
        "declare const x: unknown;\nexport const is = x instanceof ItemsClient;\n",
        "export { ItemsClient };\n",
        "export default ItemsClient;\n",
    ],
)
def test_the_allowed_value_uses_of_a_client_stay_clear_beside_an_opaque_base(
    scan_tree: Callable[..., Scan], body: str
) -> None:
    files = {"app/use2.ts": sub_file(body, "../lib/items"), "app/wrap.ts": OPAQUE_ELSEWHERE}
    scan = scan_tree(items_tree(**files), ITEMS_FRONTEND)
    assert len(scan.calls) == 2
    assert unparsed(scan, "client_subclassed") == []


def test_a_subclass_in_a_test_file_keeps_the_rows(scan_tree: Callable[..., Scan]) -> None:
    scan = scan_tree(items_tree(**{"__tests__/items.test.ts": SUBCLASS_TS}), ITEMS_FRONTEND)
    assert sorted(c["line"] for c in scan.calls) == [3, 6]
    assert unparsed(scan, "client_subclassed") == []


DYNAMIC_TS = ITEMS_TS.replace(
    "  async request(", '  async other(name: string) {\n    return this[name]("/x");\n  }\n  async request('
)


def test_a_computed_this_key_in_the_client_class_is_a_diagnostic_and_other_calls_are_read(
    scan_tree: Callable[..., Scan],
) -> None:
    scan = scan_tree(items_tree(DYNAMIC_TS), ITEMS_FRONTEND)
    [problem] = unparsed(scan, "dynamic_member")
    assert (problem.file, problem.line, problem.step) == ("frontend/lib/items.ts", 9, "read call")
    assert "reads `this` with a computed key" in problem.message
    assert sorted(c["line"] for c in scan.calls) == [3, 6]


def test_a_literal_this_key_is_not_a_dynamic_member(scan_tree: Callable[..., Scan]) -> None:
    items = DYNAMIC_TS.replace("this[name]", 'this["request"]')
    scan = scan_tree(items_tree(items), ITEMS_FRONTEND)
    assert unparsed(scan, "dynamic_member") == []


JS_FRONTEND = replace(FRONTEND, tsconfig=None, clients=(FETCH_SPEC,))


def js_tree(**files: str) -> dict[str, str]:
    return dict(files)


def not_resolved(scan: Scan) -> list[tuple[str | None, int | None]]:
    return sorted((p.file, p.line) for p in unparsed(scan, "client_not_resolved"))


def test_javascript_files_are_read_without_a_tsconfig(scan_tree: Callable[..., Scan]) -> None:
    app = (
        'const BASE = "/api";\n'
        "export function App() {\n"
        '  fetch("/api/items");\n'
        "  fetch(`${BASE}/users`);\n"
        "  return <div />;\n}\n"
    )
    users = 'export function Users() {\n  fetch("/api/users");\n  return <ul />;\n}\n'
    legacy = (
        'var LEGACY = "/api/legacy";\n'
        "export function load() { return fetch(LEGACY); }\n"
        'const { PATH } = require("./config");\n'
        "export function required() { return fetch(PATH); }\n"
    )
    config = 'module.exports = { PATH: "/api/required" };\n'
    scan = scan_tree(
        js_tree(**{"app/App.jsx": app, "app/Users.js": users, "app/legacy.cjs": legacy, "app/config.cjs": config}),
        JS_FRONTEND,
    )
    assert scan.paths("app/App.jsx", 3) == ["/api/items"]
    assert scan.paths("app/App.jsx", 4) == ["/api/users"]
    assert scan.paths("app/Users.js", 2) == ["/api/users"]
    static = [p for p in scan.kinds("unresolved_frontend_path") if "(url_not_static)" in p.message]
    assert sorted((p.file, p.line) for p in static) == [("frontend/app/legacy.cjs", 2), ("frontend/app/legacy.cjs", 4)]


def test_a_call_client_exported_with_module_exports_is_one_row_or_one_diagnostic(
    scan_tree: Callable[..., Scan],
) -> None:
    clients = (
        FETCH_SPEC,
        ClientSpec(kind="call", module="frontend/lib/api.js", export="apiJson", url_arg=0, init_arg=1),
    )
    api = "async function apiJson(url, init) {\n  return fetch(url, init);\n}\nmodule.exports = { apiJson };\n"
    use = 'const { apiJson } = require("../lib/api");\nexport const load = () => apiJson("/api/items");\n'
    scan = scan_tree(js_tree(**{"lib/api.js": api, "app/use.js": use}), replace(JS_FRONTEND, clients=clients))
    at_call = scan.at("app/use.js", 2)
    diagnostics = [p for p in scan.problems if (p.file, p.line) == ("frontend/app/use.js", 2)]
    assert len(at_call) + len(diagnostics) == 1
    assert [c["method"] for c in at_call] == ["GET"]
    assert scan.paths("app/use.js", 2) == ["/api/items"]


APIJSON_CLIENTS = (
    FETCH_SPEC,
    ClientSpec(kind="call", module="frontend/lib/api.js", export="apiJson", url_arg=0, init_arg=1),
)
APIJSON_USE = 'const { apiJson } = require("../lib/api");\nexport const load = () => apiJson("/api/items");\n'


def _apijson_scan(scan_tree: Callable[..., Scan], exports: str) -> Scan:
    api = f"async function apiJson(url, init) {{\n  return fetch(url, init);\n}}\n{exports}"
    tree = js_tree(**{"lib/api.js": api, "app/use.js": APIJSON_USE})
    return scan_tree(tree, replace(JS_FRONTEND, clients=APIJSON_CLIENTS))


ALIAS_REQUEST_JSON = (
    "export async function requestJson(url, options) {\n"
    "  const res = await fetch(url, { cache: 'no-store', ...options });\n"
    "  return res.json();\n}\n"
)
ALIAS_CLIENTS = (
    FETCH_SPEC,
    ClientSpec(kind="call", module="frontend/lib/request-json.js", export="requestJson", url_arg=0, init_arg=1),
)


def _alias_scan(scan_tree: Callable[..., Scan], use: str) -> Scan:
    tree = js_tree(**{"lib/request-json.js": ALIAS_REQUEST_JSON, "app/use.js": use})
    return scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))


def test_a_member_of_a_response_named_like_a_client_alias_is_no_diagnostic(scan_tree: Callable[..., Scan]) -> None:
    use = (
        'import { requestJson as json } from "../lib/request-json.js";\n'
        'export const a = () => json("/api/items");\n'
        'export const b = () => fetch("/api/users").then((r) => r.json());\n'
        "export async function c(parser) {\n"
        '  const r = await fetch("/api/users");\n'
        "  return [await r.json(), parser.json()];\n}\n"
    )
    scan = _alias_scan(scan_tree, use)
    assert scan.paths("app/use.js", 2) == ["/api/items"]
    assert not_resolved(scan) == []
    assert scan.problems == []


def test_a_destructured_parameter_of_an_exported_function_is_no_export(scan_tree: Callable[..., Scan]) -> None:
    use = (
        'import { requestJson as json } from "../lib/request-json.js";\n'
        "export const d = ({ json }) => json;\n"
        'export const b = () => fetch("/api/users").then((r) => r.json());\n'
    )
    scan = _alias_scan(scan_tree, use)
    assert not_resolved(scan) == []


def test_a_member_of_an_untyped_value_may_be_the_client(scan_tree: Callable[..., Scan]) -> None:
    use = (
        'import { requestJson as json } from "../lib/request-json.js";\n'
        "export const a = (x) => x.requestJson('/api/items');\n"
        "export const b = (x) => x.json('/api/items');\n"
        "export const c = () => json('/api/items');\n"
    )
    scan = _alias_scan(scan_tree, use)
    assert not_resolved(scan) == [("frontend/app/use.js", 2)]
    assert scan.paths("app/use.js", 4) == ["/api/items"]


@pytest.mark.parametrize(
    "holder",
    [
        "const o = { json };\nexport const a = (x) => x.json('/api/items');\n",
        "const o = { json: json };\nexport const a = (x) => x.json('/api/items');\n",
        "const o = { ['json']: json };\nexport const a = (x) => x.json('/api/items');\n",
        "const o = { [`json`]: json };\nexport const a = (x) => x.json('/api/items');\n",
        "const K = 'json';\nconst o = {};\no[K] = json;\nexport const a = (x) => x.json('/api/items');\n",
        "const o = {};\no.json = json;\nexport const a = (x) => x.json('/api/items');\n",
        "export const view = <Page json={json} />;\nexport const a = (props) => props.json('/api/items');\n",
    ],
)
def test_an_alias_written_as_a_property_may_be_called_through_any_object(
    scan_tree: Callable[..., Scan], holder: str
) -> None:
    use = 'import { requestJson as json } from "../lib/request-json.js";\n' + holder
    scan = _alias_scan(scan_tree, use)
    assert [line for _, line in not_resolved(scan)] == [use.count("\n")]


@pytest.mark.parametrize(
    "escape",
    [
        "const o = Object.fromEntries([['json', json]]);",
        "const o = {};\nReflect.set(o, 'json', json);",
        "function attach(o, fn) { o.json = fn; }\nattach({}, json);",
        "const make = (f) => ({ json: f });\nconst { json: j } = make(json);",
    ],
)
def test_an_alias_stored_by_a_helper_is_reported_where_it_escapes(scan_tree: Callable[..., Scan], escape: str) -> None:
    use = 'import { requestJson as json } from "../lib/request-json.js";\n' + escape + "\n"
    scan = _alias_scan(scan_tree, use)
    assert [p for p in scan.problems if p.file == "frontend/app/use.js"] != []


EXPORTED_ALIAS_LIBS = {
    "destructured": 'import * as rj from "./request-json.js";\nexport const { requestJson: json } = rj;\n',
    "declared": 'import { requestJson } from "./request-json.js";\nexport const json = requestJson;\n',
    "listed": 'import { requestJson } from "./request-json.js";\nexport { requestJson as json };\n',
}
EXPORTED_ALIAS_USES = {
    "js namespace": ("app/use.js", 'import * as a from "../lib/api.js";\nexport const f = () => a.json("/api/y1");\n'),
    "ts namespace": ("app/use.ts", 'import * as a from "../lib/api.js";\nexport const f = () => a.json("/api/y1");\n'),
    "require": ("app/use.js", 'const a = require("../lib/api.js");\nexport const f = () => a.json("/api/y1");\n'),
    "barrel": (
        "app/use.js",
        'import * as a from "../lib/index.js";\nexport const f = () => a.json("/api/y1");\n',
    ),
}


@pytest.mark.parametrize("use", EXPORTED_ALIAS_USES)
@pytest.mark.parametrize("lib", EXPORTED_ALIAS_LIBS)
def test_a_call_of_a_client_exported_under_another_name_is_never_dropped(
    scan_tree: Callable[..., Scan], lib: str, use: str
) -> None:
    path, source = EXPORTED_ALIAS_USES[use]
    tree = {
        "lib/request-json.js": ALIAS_REQUEST_JSON,
        "lib/api.js": EXPORTED_ALIAS_LIBS[lib],
        "lib/index.js": 'export * from "./api.js";\n',
        path: source,
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    file = f"frontend/{path}"
    assert len(scan.at(path, 2)) + len([p for p in scan.problems if (p.file, p.line) == (file, 2)]) >= 1


def test_an_instance_exported_under_another_name_is_never_dropped(scan_tree: Callable[..., Scan]) -> None:
    clients = (FETCH_SPEC, ClientSpec(kind="instance", module="frontend/lib/http.js", export="api", base_path="/api"))
    tree = {
        "lib/http.js": "export const api = { get(url) { return fetch(url); } };\n",
        "lib/api.js": 'import * as h from "./http.js";\nexport const { api: http } = h;\n',
        "app/use.js": 'import * as a from "../lib/api.js";\nexport const f = () => a.http.get("/users");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=clients))
    assert (
        len(scan.at("app/use.js", 2))
        + len([p for p in scan.problems if (p.file, p.line) == ("frontend/app/use.js", 2)])
        >= 1
    )


def _outcomes(scan: Scan, path: str, line: int) -> tuple[list[str], int]:
    file = f"frontend/{path}"
    return scan.paths(path, line), len([p for p in scan.problems if (p.file, p.line) == (file, line)])


def test_a_client_exported_by_commonjs_under_another_name_is_a_row(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "lib/request-json.js": ALIAS_REQUEST_JSON,
        "lib/api.js": (
            'const { requestJson } = require("./request-json.js");\nmodule.exports = { json: requestJson };\n'
        ),
        "app/use.js": 'const c = require("../lib/api.js");\nexport const f = () => c.json("/api/x");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2) == (["/api/x"], 0)


CJS_REQUEST_JSON = 'const { requestJson } = require("./request-json.js");\n'
# Ways a CommonJS file exports the client as `send`.
RENAMING_EXPORTS = {
    "member": "exports.send = requestJson;",
    "module-member": "module.exports.send = requestJson;",
    "literal": "module.exports = { send: requestJson };",
    "literal-member": 'module.exports = { send: require("./request-json.js").requestJson };',
    "literal-getter": "module.exports = { get send() { return requestJson; } };",
    "element": 'exports["send"] = requestJson;',
    "own-member": "exports.requestJson = requestJson;\nexports.send = exports.requestJson;",
    "define-value": 'Object.defineProperty(exports, "send", { value: requestJson });',
    "define-get": 'Object.defineProperty(exports, "send", { enumerable: true, get() { return requestJson; } });',
    "define-get-member": 'const api = require("./request-json.js");\n'
    'Object.defineProperty(exports, "send", { enumerable: true, get: function () { return api.requestJson; } });',
}
RENAMED_TAKES = {
    "member": ("app/use.js", 'const c = require("../lib/api.js");\nc.send("/api/x");\n'),
    "name": ("app/use.js", 'const { send } = require("../lib/api.js");\nsend("/api/x");\n'),
    "named-import": ("app/use.js", 'import { send } from "../lib/api.js";\nsend("/api/x");\n'),
    "namespace": ("app/use.js", 'import * as c from "../lib/api.js";\nc.send("/api/x");\n'),
    "ts": ("app/use.ts", 'const c = require("../lib/api.js");\nc.send("/api/x");\n'),
}


def _cjs_scan(
    scan_tree: Callable[..., Scan], api: str, path: str, use: str, others: dict[str, str] | None = None
) -> Scan:
    tree = {"lib/request-json.js": ALIAS_REQUEST_JSON, "lib/api.js": api, path: use, **(others or {})}
    return scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))


@pytest.mark.parametrize("take", RENAMED_TAKES)
@pytest.mark.parametrize("export", RENAMING_EXPORTS)
def test_a_client_commonjs_exports_as_send_is_a_row_or_reported(
    scan_tree: Callable[..., Scan], export: str, take: str
) -> None:
    path, use = RENAMED_TAKES[take]
    scan = _cjs_scan(scan_tree, CJS_REQUEST_JSON + RENAMING_EXPORTS[export] + "\n", path, use)
    assert _outcomes(scan, path, 2) == (["/api/x"], 0)


@pytest.mark.parametrize("take", RENAMED_TAKES)
@pytest.mark.parametrize("target", ["exports", "module.exports"])
def test_a_client_object_assign_exports_as_send_is_reported(
    scan_tree: Callable[..., Scan], target: str, take: str
) -> None:
    path, use = RENAMED_TAKES[take]
    scan = _cjs_scan(scan_tree, CJS_REQUEST_JSON + f"Object.assign({target}, {{ send: requestJson }});\n", path, use)
    assert _outcomes(scan, path, 2) == ([], 1)


# Ways a CommonJS file exports the client as its whole `module.exports`, and ways to take it under another name.
WHOLE_EXPORTS = {
    "whole": CJS_REQUEST_JSON + "module.exports = requestJson;\n",
    "member": 'module.exports = require("./request-json.js").requestJson;\n',
    "chain": CJS_REQUEST_JSON + "exports = module.exports = requestJson;\n",
    "re-export": 'module.exports = require("./whole.js");\n',
    "from-default": CJS_REQUEST_JSON + "exports.default = requestJson;\nmodule.exports = exports.default;\n",
}
WHOLE_TAKES = {
    "held": ("app/use.js", 'const send = require("../lib/api.js");\nsend("/api/x");\n'),
    "inline": ("app/use.js", '\nrequire("../lib/api.js")("/api/x");\n'),
    "default-import": ("app/use.js", 'import send from "../lib/api.js";\nsend("/api/x");\n'),
    "import-equals": ("app/use.ts", 'import send = require("../lib/api.js");\nsend("/api/x");\n'),
}


@pytest.mark.parametrize("take", WHOLE_TAKES)
@pytest.mark.parametrize("export", WHOLE_EXPORTS)
def test_a_client_that_is_a_whole_commonjs_export_is_followed_under_any_name(
    scan_tree: Callable[..., Scan], export: str, take: str
) -> None:
    path, use = WHOLE_TAKES[take]
    others = {"lib/whole.js": WHOLE_EXPORTS["whole"]}
    scan = _cjs_scan(scan_tree, WHOLE_EXPORTS[export], path, use, others)
    rows, reported = _outcomes(scan, path, 2)
    assert (rows, reported) in ((["/api/x"], 0), ([], 1))
    # The checker types neither what `import =` gives in every form, nor what `module.exports = exports.default` holds
    # for a name that takes it, so only that it is said is asked of those.
    assert take == "import-equals" or (export == "from-default" and take != "inline") or rows == ["/api/x"]


@pytest.mark.parametrize(
    ("api", "call"),
    [
        ("exports.send = requestJson;\nexports.send = () => {};", "c.send"),
        ("if (window.on) module.exports = requestJson;", "c"),
        ("module.exports = requestJson;\nmodule.exports = (u) => u;", "c"),
        ("exports.init = () => {\n  module.exports = { send: requestJson };\n};", "c.send"),
    ],
    ids=["twice", "branch", "replaced", "never-run"],
)
def test_a_renamed_export_that_may_not_hold_the_client_is_reported(
    scan_tree: Callable[..., Scan], api: str, call: str
) -> None:
    use = f'const c = require("../lib/api.js");\n{call}("/api/x");\n'
    scan = _cjs_scan(scan_tree, CJS_REQUEST_JSON + api + "\n", "app/use.js", use)
    assert _outcomes(scan, "app/use.js", 2) == ([], 1)


REASSIGNED_TAKES = {
    "called": 'require("../lib/api.js")("/api/x");\n',
    "held": 'const send = require("../lib/api.js"); send("/api/x");\n',
    "member": 'require("../lib/api.js").requestJson("/api/x");\n',
    "destructured": 'const { requestJson } = require("../lib/api.js"); requestJson("/api/x");\n',
    "holder": 'const box = {}; box.api = require("../lib/api.js"); box.api.requestJson("/api/x");\n',
}


@pytest.mark.parametrize("take", REASSIGNED_TAKES)
def test_a_call_through_a_reassigned_require_is_reported(scan_tree: Callable[..., Scan], take: str) -> None:
    whole = take in ("called", "held")
    api = CJS_REQUEST_JSON + ("module.exports = requestJson;\n" if whole else "exports.requestJson = requestJson;\n")
    scan = _cjs_scan(scan_tree, api, "app/use.js", "require = () => (u) => u;\n" + REASSIGNED_TAKES[take])
    rows, reported = _outcomes(scan, "app/use.js", 2)
    assert rows == []
    assert reported >= 1


@pytest.mark.parametrize(
    "export",
    [
        "exports.json = requestJson;",
        'exports["json"] = requestJson;',
        "module.exports.json = requestJson;",
        "exports.requestJson = requestJson;",
        "module.exports = exports.json = requestJson;",
    ],
)
def test_a_line_that_exports_a_client_under_a_name_reports_it_once(scan_tree: Callable[..., Scan], export: str) -> None:
    scan = _cjs_scan(scan_tree, CJS_REQUEST_JSON + export + "\n", "app/use.js", "")
    assert _outcomes(scan, "lib/api.js", 2) == ([], 1)


# Calls that share a name with what a CommonJS file exports a client under, or with no export, on objects that are not
# the client.
BYSTANDING_CALLS = (
    "export async function a(map, id) {\n"
    '  const response = await fetch("/api/users");\n'
    "  await response.json();\n"
    "  map.get(id);\n"
    "  map.post(id);\n}\n"
    "const bus = { send(u) { return u; } };\n"
    'bus.send("/api/x");\n'
    "class Socket {\n  send(u) { return u; }\n}\n"
    'new Socket().send("/api/x");\n'
)


@pytest.mark.parametrize("export", RENAMING_EXPORTS)
def test_a_renamed_export_reports_no_call_on_an_object_that_declares_the_member(
    scan_tree: Callable[..., Scan], export: str
) -> None:
    api = CJS_REQUEST_JSON + RENAMING_EXPORTS[export] + "\n"
    scan = _cjs_scan(scan_tree, api, "app/use.js", BYSTANDING_CALLS)
    assert scan.paths("app/use.js", 2) == ["/api/users"]
    assert [p for p in scan.problems if p.file == "frontend/app/use.js"] == []


@pytest.mark.parametrize(
    "api", ["exports.send = (u) => u;", "module.exports = { send: (u) => u };"], ids=["member", "literal"]
)
def test_an_export_that_holds_no_client_adds_no_name(scan_tree: Callable[..., Scan], api: str) -> None:
    use = 'export const f = (socket) => socket.send("/api/x");\n'
    assert _cjs_scan(scan_tree, api + "\n", "app/use.js", use).problems == []


USERS = 'const { requestJson } = require("./request-json.js");\nexports.default = requestJson;\n'
USERS_ES = 'import { requestJson } from "./request-json.js";\nexport default requestJson;\n'
NAMESPACE_TAKES = {
    "named-import": 'import { users } from "../lib/api.js";\nusers.default("/api/x");\n',
    "namespace": 'import * as api from "../lib/api.js";\napi.users.default("/api/x");\n',
    "require": 'const { users } = require("../lib/api.js");\nusers.default("/api/x");\n',
    "await-import": 'const { users } = await import("../lib/api.js");\nusers.default("/api/x");\n',
    "await-import-renamed": 'const { users: u } = await import("../lib/api.js");\nu.default("/api/x");\n',
    "then": '\nimport("../lib/api.js").then(({ users }) => users.default("/api/x"));\n',
}


@pytest.mark.parametrize("take", NAMESPACE_TAKES)
@pytest.mark.parametrize(("users", "called"), [(USERS, False), (USERS_ES, True)], ids=["commonjs", "es"])
def test_the_default_of_a_namespace_is_the_same_however_it_was_taken(
    scan_tree: Callable[..., Scan], take: str, users: str, called: bool
) -> None:
    api = 'import * as users from "./users.js";\nexport { users };\n'
    scan = _cjs_scan(scan_tree, api, "app/use.js", NAMESPACE_TAKES[take], {"lib/users.js": users})
    assert _outcomes(scan, "app/use.js", 2) == ((["/api/x"], 0) if called else ([], 1))


def test_the_default_of_a_module_read_through_a_namespace_is_a_row(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "lib/request-json.js": ALIAS_REQUEST_JSON,
        "lib/rj.js": 'import { requestJson } from "./request-json.js";\nexport default requestJson;\n',
        "app/use.js": 'import * as d from "../lib/rj.js";\nexport const f = () => d.default("/api/x");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2) == (["/api/x"], 0)


@pytest.mark.parametrize(
    "use",
    [
        'import * as ns from "../lib/api.js";\nconst { json: j } = ns;\nexport const f = () => j("/api/x");\n',
        'import * as ns from "../lib/api.js";\nconst { json } = ns;\nexport const f = () => json("/api/x");\n',
        'export const f = () => import("../lib/api.js").then(({ json }) => json("/api/x"));\n',
        'export const f = async () => { const { json } = await import("../lib/api.js"); return json("/api/x"); };\n',
    ],
)
def test_a_client_destructured_from_the_namespace_of_a_destructured_alias_export_is_a_row(
    scan_tree: Callable[..., Scan], use: str
) -> None:
    tree = {
        "lib/request-json.js": ALIAS_REQUEST_JSON,
        "lib/api.js": EXPORTED_ALIAS_LIBS["destructured"],
        "app/use.js": use,
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    line = use.count("\n")
    assert _outcomes(scan, "app/use.js", line) == (["/api/x"], 0)


NESTED_USE = 'import { json } from "../lib/api.js";\nexport const f = () => json("/api/x");\n'
NESTED_RJ = 'import * as rj from "./request-json.js";\n'


def _nested_scan(scan_tree: Callable[..., Scan], lib: str, use: str = NESTED_USE) -> Scan:
    tree = {"lib/request-json.js": ALIAS_REQUEST_JSON, "lib/api.js": lib, "app/use.js": use}
    return scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))


def test_a_client_exported_through_a_nested_destructuring_is_a_row(scan_tree: Callable[..., Scan]) -> None:
    scan = _nested_scan(scan_tree, NESTED_RJ + "export const { inner: { requestJson: json } } = { inner: rj };\n")
    assert _outcomes(scan, "app/use.js", 2) == (["/api/x"], 0)


@pytest.mark.parametrize(
    "lib",
    [
        NESTED_RJ + "const o = { inner: rj };\nexport const { inner: { requestJson: json } } = o;\n",
        NESTED_RJ
        + "const o = { inner: rj };\no.inner = { requestJson: (u) => u };\n"
        + "export const { inner: { requestJson: json } } = o;\n",
        NESTED_RJ + "export let { requestJson: json } = rj;\njson = (u) => u;\n",
        NESTED_RJ + "export let { inner: { requestJson: json } } = { inner: rj };\njson = (u) => u;\n",
    ],
)
def test_a_client_a_later_write_may_have_changed_is_a_diagnostic_not_a_row(
    scan_tree: Callable[..., Scan], lib: str
) -> None:
    scan = _nested_scan(scan_tree, lib)
    assert _outcomes(scan, "app/use.js", 2) == ([], 1)


def test_a_method_in_the_object_a_client_is_destructured_from_is_not_the_client(scan_tree: Callable[..., Scan]) -> None:
    lib = "export const { inner: { requestJson: json } } = { inner: { requestJson(u) { return u; } } };\n"
    scan = _nested_scan(scan_tree, lib)
    assert _outcomes(scan, "app/use.js", 2) == ([], 0)


def test_a_local_const_object_changed_later_is_a_diagnostic(scan_tree: Callable[..., Scan]) -> None:
    use = (
        'import * as rj from "../lib/request-json.js";\n'
        "const o = { a: rj };\no.a = { requestJson: (u) => u };\n"
        "const { a: { requestJson: j } } = o;\n"
        'export const f = () => j("/api/x");\n'
    )
    scan = _nested_scan(scan_tree, "export const unused = 1;\n", use)
    assert _outcomes(scan, "app/use.js", 5) == ([], 1)


def test_a_binding_that_loops_through_its_own_module_ends(scan_tree: Callable[..., Scan]) -> None:
    lib = (
        'declare const x: typeof import("./self");\n'
        "export const { requestJson } = x;\n"
        'export const f = () => requestJson("/api/x");\n'
    )
    tree = {"lib/request-json.js": ALIAS_REQUEST_JSON, "lib/self.ts": lib}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "lib/self.ts", 3)[1] <= 1


def test_a_client_exported_through_a_destructured_array_is_a_diagnostic(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "lib/request-json.js": ALIAS_REQUEST_JSON,
        "lib/api.js": 'import * as rj from "./request-json.js";\nexport const [{ requestJson: json }] = [rj];\n',
        "app/use.js": 'import * as a from "../lib/api.js";\nexport const f = () => a.json("/api/x");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2) == ([], 1)


DEFAULT_LIB = {
    "lib/request-json.js": ALIAS_REQUEST_JSON,
    "lib/rj.js": 'import { requestJson } from "./request-json.js";\nexport default requestJson;\n',
    "lib/other.js": "export default function other(u) { return u; }\n",
    "lib/index.js": 'export * as rjns from "./rj.js";\n',
    "lib/data.json": '{"default": 1}',
}


def _default_scan(scan_tree: Callable[..., Scan], use: str) -> Scan:
    return scan_tree({**DEFAULT_LIB, "app/use.js": use}, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))


@pytest.mark.parametrize(
    "use",
    [
        'import { z } from "zod";\nexport const s = z.string().default("x");\n',
        'export const m = () => import("../lib/other.js").then((m) => m.default);\n',
        'export const m = () => import("../lib/other.js").then((m) => m.default("/api/x"));\n',
        'export const r = require("react").default;\n',
        'export const c = async () => (await import("pkg")).default;\n',
        'import * as d from "../lib/data.json";\nexport const j = d.default;\n',
        "export const p = (s) => JSON.parse(s).default;\n",
        "export const o = (opts) => opts.default;\n",
        "export const o = (opts) => opts.default('/api/x');\n",
        "export const o = (opts) => opts['default'];\n",
        'export const c = async () => (await import("../lib/other.js")).default("/api/x");\n',
        "export const g = (opts) => { const { default: d } = opts; return d('/api/x'); };\n",
        (
            'import * as ns from "../lib/other.js";\nexport const n = ns.default("/api/x");\n'
            "export const s = (f) => f(ns);\n"
        ),
    ],
)
def test_a_default_member_of_a_value_not_proven_to_default_export_a_client_is_no_diagnostic(
    scan_tree: Callable[..., Scan], use: str
) -> None:
    scan = _default_scan(scan_tree, use)
    assert scan.problems == []


@pytest.mark.parametrize(
    "use",
    [
        'import { z } from "zod";\nexport const s = z.string().default("x");\n',
        'export const m = () => import("../lib/other.js").then((m) => m.default);\n',
        "export const o = (opts) => opts.default;\n",
    ],
)
def test_a_default_exported_instance_makes_no_diagnostic_on_other_default_members(
    scan_tree: Callable[..., Scan], use: str
) -> None:
    clients = (FETCH_SPEC, ClientSpec(kind="instance", module="frontend/lib/http.js", export="api", base_path="/api"))
    tree = {
        "lib/http.js": "export const api = { get(url) { return fetch(url); } };\nexport default api;\n",
        "lib/other.js": "export default function other(u) { return u; }\n",
        "app/use.js": use,
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=clients))
    assert [p for p in scan.problems if p.file == "frontend/app/use.js"] == []


@pytest.mark.parametrize(
    "use",
    [
        'import * as d from "../lib/rj.js";\nexport const f = () => d.default("/api/x");\n',
        'import * as d from "../lib/rj.js";\nexport const f = () => d["default"]("/api/x");\n',
        'const d = require("../lib/rj.js");\nexport const f = () => d.default("/api/x");\n',
        'import * as d from "../lib/rj.js";\nconst g = d.default;\nexport const f = () => g("/api/x");\n',
        'import * as d from "../lib/rj.js";\nconst { default: g } = d;\nexport const f = () => g("/api/x");\n',
        'export const f = () => import("../lib/rj.js").then((m) => m.default("/api/x"));\n',
        'export const f = () => import("../lib/rj.js").then(({ default: g }) => g("/api/x"));\n',
        'export const f = async () => (await import("../lib/rj.js")).default("/api/x");\n',
    ],
)
def test_the_default_of_a_module_is_a_row_where_the_module_is_proven(scan_tree: Callable[..., Scan], use: str) -> None:
    scan = _default_scan(scan_tree, use)
    line = use.count("\n")
    assert _outcomes(scan, "app/use.js", line) == (["/api/x"], 0)


@pytest.mark.parametrize(
    "use",
    [
        'import * as d from "../lib/rj.js";\nexport const f = () => register(d);\n',
        'const d = require("../lib/rj.js");\nexport const f = () => register(d);\n',
        'export const f = () => import("../lib/rj.js").then((m) => register(m));\n',
        'export const f = async () => register(await import("../lib/rj.js"));\n',
        'export const f = () => register(require("../lib/rj.js"));\n',
        'export const f = () => import("../lib/rj.js").then(handler);\n',
        'export const f = () => import("../lib/rj.js");\n',
        'let m = require("../lib/rj.js");\nexport const f = () => register(m);\n',
        'import * as i from "../lib/index.js";\nexport const f = () => register(i.rjns);\n',
    ],
)
def test_a_module_whose_default_is_a_client_is_reported_where_it_escapes(
    scan_tree: Callable[..., Scan], use: str
) -> None:
    scan = _default_scan(scan_tree, use)
    assert _outcomes(scan, "app/use.js", use.count("\n"))[1] == 1
    assert all(scan.at("app/use.js", n) == [] for n in range(1, use.count("\n") + 1))


@pytest.mark.parametrize(
    "rewrite",
    [
        "m = other;",
        "[m] = [other];",
        "for (m of others) {}",
        "const set = () => { m = other; };",
        "eval('m = other');",
        "with ({}) { m = other; }",
    ],
)
@pytest.mark.parametrize("keyword", ["let", "var"])
def test_a_module_holder_that_is_assigned_gives_no_row(
    scan_tree: Callable[..., Scan], keyword: str, rewrite: str
) -> None:
    use = f'{keyword} m = require("../lib/rj.js");\n{rewrite}\nexport const f = () => m.default("/api/x");\n'
    scan = _default_scan(scan_tree, use)
    assert all(scan.at("app/use.js", n) == [] for n in (1, 2, 3))
    assert _outcomes(scan, "app/use.js", 3)[1] >= 1


MEMBER_API = 'const { requestJson } = require("./request-json.js");\nmodule.exports = { requestJson };\n'


@pytest.mark.parametrize("rewrite", ["c = other;", "const set = () => { c = other; };", "eval('c = other');"])
def test_a_rewritten_receiver_of_a_named_member_gives_no_row(scan_tree: Callable[..., Scan], rewrite: str) -> None:
    use = f'let c = require("../lib/api.js");\n{rewrite}\nexport const f = () => c.requestJson("/api/x");\n'
    tree = {"lib/request-json.js": ALIAS_REQUEST_JSON, "lib/api.js": MEMBER_API, "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert all(scan.at("app/use.js", n) == [] for n in (1, 2, 3))
    assert _outcomes(scan, "app/use.js", 3)[1] >= 1


@pytest.mark.parametrize(
    "use",
    [
        "interface R { json(): Promise<unknown>; }\nexport async function f(r: R) { r = r; return r.json(); }\n",
        (
            "class S { requestJson(u: string) { return u; } }\n"
            'export function f(s?: S) { s = s || new S(); return s.requestJson("/x"); }\n'
        ),
        (
            "class S { requestJson(u: string) { return u; } }\n"
            'export function f() { let s = new S(); s = new S(); return s.requestJson("/x"); }\n'
        ),
        "export function h(ctx: { api: { get(u: string): void } }) { ctx = { ...ctx }; return ctx.api.get('/x'); }\n",
    ],
)
def test_a_rewritten_receiver_that_is_no_client_is_no_diagnostic(scan_tree: Callable[..., Scan], use: str) -> None:
    clients = (
        FETCH_SPEC,
        ClientSpec(kind="call", module="frontend/lib/request-json.js", export="requestJson", url_arg=0, init_arg=1),
        ClientSpec(kind="instance", module="frontend/lib/http.js", export="api", base_path="/api"),
    )
    tree = {
        "lib/request-json.js": ALIAS_REQUEST_JSON,
        "lib/http.js": "export const api = { get(url) { return fetch(url); } };\nexport default api;\n",
        "lib/alias.js": 'export { requestJson as json } from "./request-json.js";\n',
        "app/use.ts": use,
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=clients))
    assert [p for p in scan.problems if p.file == "frontend/app/use.ts"] == []


@pytest.mark.parametrize(
    "use",
    [
        'import { m } from "../lib/x.js";\nexport const f = () => register(m);\n',
        'import { m } from "../lib/x.js";\nconst n = m;\nexport const f = () => register(n);\n',
        'import { m as k } from "../lib/x.js";\nexport const f = () => register(k);\n',
    ],
)
def test_a_module_held_by_an_imported_constant_is_reported_where_it_escapes(
    scan_tree: Callable[..., Scan], use: str
) -> None:
    tree = {**DEFAULT_LIB, "lib/x.js": 'export const m = await import("./rj.js");\n', "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    last = use.count("\n")
    assert _outcomes(scan, "app/use.js", last)[1] == 1
    assert sum(_outcomes(scan, "app/use.js", n)[1] for n in range(1, last)) == 0


@pytest.mark.parametrize(
    ("lib", "use"),
    [
        (
            'const local = await import("./rj.js");\nexport { local };\n',
            'import { local } from "../lib/x.js";\nexport const f = () => register(local);\n',
        ),
        (
            'const local = await import("./rj.js");\nexport { local as X };\n',
            'import { X } from "../lib/x.js";\nexport const f = () => register(X);\n',
        ),
        (
            'const local = require("./rj.js");\nexport default local;\n',
            'import X from "../lib/x.js";\nexport const f = () => register(X);\n',
        ),
    ],
)
def test_a_module_exported_by_a_listed_or_default_export_is_reported_where_the_importer_lets_it_escape(
    scan_tree: Callable[..., Scan], lib: str, use: str
) -> None:
    tree = {**DEFAULT_LIB, "lib/x.js": lib, "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2)[1] == 1
    assert _outcomes(scan, "app/use.js", 1)[1] == 0


def test_an_exported_const_copy_of_a_namespace_is_read_through_its_export(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        **DEFAULT_LIB,
        "lib/copy.js": 'import * as rjns0 from "./rj.js";\nexport const rjns = rjns0;\n',
        "app/use.js": 'import * as i from "../lib/copy.js";\nexport const f = () => i.rjns.default("/api/x");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2) == (["/api/x"], 0)


@pytest.mark.parametrize(
    ("lib", "name"),
    [
        ('import * as d0 from "./rj.js";\nexport const n = d0;\n', "n"),
        ('import * as d from "./rj.js";\nexport { d };\n', "d"),
        ('import * as d from "./rj.js";\nexport { d as k };\n', "k"),
        ('import { m } from "./y.js";\nexport { m as k };\n', "k"),
    ],
)
def test_a_namespace_exported_by_another_file_is_reported_where_the_importer_lets_it_escape(
    scan_tree: Callable[..., Scan], lib: str, name: str
) -> None:
    tree = {
        **DEFAULT_LIB,
        "lib/y.js": 'export const m = await import("./rj.js");\n',
        "lib/x.js": lib,
        "app/use.js": f'import {{ {name} }} from "../lib/x.js";\nexport const f = () => register({name});\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2)[1] == 1
    assert _outcomes(scan, "app/use.js", 1)[1] == 0


@pytest.mark.parametrize(
    ("reexport", "use"),
    [
        ('export { default } from "./x.js";\n', 'import q from "../lib/re.js";\nexport const f = () => register(q);\n'),
        (
            'export { default as k } from "./x.js";\n',
            'import { k } from "../lib/re.js";\nexport const f = () => register(k);\n',
        ),
        (
            'export { default as k } from "./x.js";\n',
            'import * as r from "../lib/re.js";\nexport const f = () => register(r.k);\n',
        ),
        (
            'export { k as j } from "./re0.js";\n',
            'import { j } from "../lib/re.js";\nexport const f = () => register(j);\n',
        ),
    ],
)
def test_a_default_re_exported_by_name_is_reported_where_the_importer_lets_it_escape(
    scan_tree: Callable[..., Scan], reexport: str, use: str
) -> None:
    tree = {
        **DEFAULT_LIB,
        "lib/x.js": 'const m = await import("./rj.js");\nexport default m;\n',
        "lib/re0.js": 'export { default as k } from "./x.js";\n',
        "lib/re.js": reexport,
        "app/use.js": use,
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2)[1] == 1
    assert _outcomes(scan, "app/use.js", 1)[1] == 0


ALIASED_TSCONFIG = json.dumps(
    {
        "compilerOptions": {
            "module": "esnext",
            "moduleResolution": "bundler",
            "allowJs": True,
            "paths": {"@holder": ["./lib/hold.js"], "@rjns": ["./lib/rj.js"]},
        }
    }
)


@pytest.mark.parametrize(
    "use",
    [
        'import h from "@holder";\nexport const f = () => register(h);\n',
        'import * as ns from "@rjns";\nexport const f = () => register(ns);\n',
    ],
)
def test_a_module_imported_through_a_path_alias_is_reported_where_it_escapes(
    scan_tree: Callable[..., Scan], use: str
) -> None:
    tree = {
        **DEFAULT_LIB,
        "tsconfig.json": ALIASED_TSCONFIG,
        "lib/hold.js": 'const local = await import("./rj.js");\nexport default local;\n',
        "app/use.js": use,
    }
    scan = scan_tree(tree, replace(FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2)[1] == 1


@pytest.mark.parametrize(
    "use",
    [
        'const m = await import ("../lib/rj.js");\nregister(m);\n',
        'const m = require ("../lib/rj.js");\nregister(m);\n',
        'const m = await import/**/("../lib/rj.js");\nregister(m);\n',
        'const m = require // note\n("../lib/rj.js");\nregister(m);\n',
    ],
)
def test_a_load_call_with_space_or_a_comment_before_its_parenthesis_is_still_read(
    scan_tree: Callable[..., Scan], use: str
) -> None:
    scan = _default_scan(scan_tree, use)
    assert _outcomes(scan, "app/use.js", use.count("\n"))[1] == 1


@pytest.mark.parametrize(
    "lib",
    [
        'import * as m from "./rj.js";\nexport { m as "a(b" };\n',
        'export * as "a(b" from "./rj.js";\n',
        'import * as m from "./rj.js";\nexport { m as ns$ };\n',
    ],
)
def test_an_export_name_with_regex_characters_fails_no_file(scan_tree: Callable[..., Scan], lib: str) -> None:
    tree = {**DEFAULT_LIB, "lib/b.js": lib, "app/use.js": "export const f = (i) => i.ns;\n"}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert [p.message for p in scan.problems if p.kind == "analysis_failed"] == []


@pytest.mark.parametrize(
    "lib",
    [
        'export { default } from "";\n',
        'import x from "";\nexport const y = x;\n',
        'const x = require("");\nexport const y = x;\n',
    ],
)
def test_an_empty_specifier_fails_no_file(scan_tree: Callable[..., Scan], lib: str) -> None:
    tree = {**DEFAULT_LIB, "lib/hold.js": 'const m = await import("./rj.js");\nexport default m;\n', "lib/re.js": lib}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert [p.message for p in scan.problems if p.kind == "analysis_failed"] == []


@pytest.mark.os_dependent
def test_a_bare_specifier_is_resolved_from_the_importing_directory(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    tree = {
        **DEFAULT_LIB,
        "lib/plain/index.js": "export default function plain(u) { return u; }\n",
        "lib/hold/index.js": 'const m = await import("../rj.js");\nexport default m;\n',
        "a/x.js": 'import p from "pkg";\nexport const q = p;\n',
        "b/use.js": 'import h from "pkg";\nexport const f = () => register(h);\n',
    }
    write_tree(tmp_path, tree)
    for directory, target in (("a", "plain"), ("b", "hold")):
        modules = tmp_path / "frontend" / directory / "node_modules"
        modules.mkdir()
        (modules / "pkg").symlink_to(f"../../lib/{target}")
    scan = Scan(
        tmp_path, route_map.scan_frontend(tmp_path, replace(JS_FRONTEND, clients=ALIAS_CLIENTS), typescript_toolchain)
    )
    assert _outcomes(scan, "b/use.js", 2)[1] == 1


@pytest.mark.parametrize(
    "use",
    [
        'import * as d from "../lib/rj.js";\nexport function g() { d: for (;;) { break d; } }\n',
        'import * as d from "../lib/rj.js";\nexport function g() { d: for (;;) { continue d; } }\n',
    ],
)
def test_a_label_named_like_a_holder_is_no_use_of_it(scan_tree: Callable[..., Scan], use: str) -> None:
    scan = _default_scan(scan_tree, use)
    assert [p for p in scan.problems if p.file == "frontend/app/use.js"] == []


def test_a_qualified_type_name_ending_in_a_holder_name_is_no_use_of_it(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        **DEFAULT_LIB,
        "app/use.ts": (
            'import * as d from "../lib/rj.js";\ndeclare namespace Other { type d = number }\n'
            "export let v: Other.d = 1;\nexport const w: typeof d.default | undefined = undefined;\n"
        ),
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert [p for p in scan.problems if p.file == "frontend/app/use.ts"] == []


@pytest.mark.parametrize(
    "use",
    [
        'import * as d from "../lib/rj.js";\nexport const a = (d) => register(d);\n',
        'import * as d from "../lib/rj.js";\nexport function b() { try { run(); } catch (d) { register(d); } }\n',
        'import * as d from "../lib/rj.js";\nexport function c() { const d = 1; return register(d); }\n',
        'import h from "../lib/hold.js";\nexport function c(h) { return register(h); }\n',
    ],
)
def test_a_name_that_shadows_an_imported_holder_is_no_use_of_it(scan_tree: Callable[..., Scan], use: str) -> None:
    tree = {**DEFAULT_LIB, "lib/hold.js": 'const m = await import("./rj.js");\nexport default m;\n', "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert [p for p in scan.problems if p.file == "frontend/app/use.js"] == []


@pytest.mark.parametrize(
    "reexport",
    ['export { default } from "@holder";\n', 'export { default as q } from "@holder";\n'],
)
def test_a_default_re_exported_through_an_alias_is_reported_where_the_importer_lets_it_escape(
    scan_tree: Callable[..., Scan], reexport: str
) -> None:
    named = "as q" in reexport
    use = (
        'import { q } from "../lib/re.js";\nexport const f = () => register(q);\n'
        if named
        else 'import q from "../lib/re.js";\nexport const f = () => register(q);\n'
    )
    tree = {
        **DEFAULT_LIB,
        "tsconfig.json": ALIASED_TSCONFIG,
        "lib/hold.js": 'const local = await import("./rj.js");\nexport default local;\n',
        "lib/re.js": reexport,
        "app/use.js": use,
    }
    scan = scan_tree(tree, replace(FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2)[1] == 1


def test_an_alias_re_export_is_resolved_before_any_early_read_of_the_export_names(
    scan_tree: Callable[..., Scan],
) -> None:
    tree = {
        **DEFAULT_LIB,
        "tsconfig.json": ALIASED_TSCONFIG,
        "lib/hold.js": 'const local = await import("./rj.js");\nexport default local;\n',
        "lib/re.js": 'export { default } from "@holder";\n',
        "app/use.js": 'import q from "../lib/re.js";\nexport const f = () => register(q);\n',
        "app/early.js": 'import * as i from "../lib/index.js";\nexport const g = i.rjns.default;\n',
    }
    scan = scan_tree(tree, replace(FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2)[1] == 1


def test_an_alias_re_export_of_a_file_with_a_known_base_name_is_followed(scan_tree: Callable[..., Scan]) -> None:
    tsconfig = json.dumps(
        {
            "compilerOptions": {
                "module": "esnext",
                "moduleResolution": "bundler",
                "allowJs": True,
                "paths": {"@mid": ["./lib/b/hold.js"], "@h": ["./lib/hold.js"]},
            }
        }
    )
    tree = {
        **DEFAULT_LIB,
        "tsconfig.json": tsconfig,
        "lib/hold.js": 'const local = await import("./rj.js");\nexport default local;\n',
        "lib/a.js": 'export { default } from "@mid";\n',
        "lib/b/hold.js": 'export { default } from "@h";\n',
        "app/use.js": 'import q from "../lib/a.js";\nexport const f = () => register(q);\n',
    }
    scan = scan_tree(tree, replace(FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2)[1] == 1


def test_a_re_export_from_a_declared_package_name_shared_with_a_base_url_file_is_followed(
    scan_tree: Callable[..., Scan],
) -> None:
    tree = {
        **DEFAULT_LIB,
        "package.json": '{"dependencies": {"hold": "1.0.0"}}',
        "tsconfig.json": json.dumps(
            {
                "compilerOptions": {
                    "module": "esnext",
                    "moduleResolution": "bundler",
                    "allowJs": True,
                    "baseUrl": "./lib",
                }
            }
        ),
        "lib/hold.js": 'const local = await import("./rj.js");\nexport default local;\n',
        "lib/re.js": 'export { default } from "hold";\n',
        "app/use.js": 'import q from "../lib/re.js";\nexport const f = () => register(q);\n',
    }
    scan = scan_tree(tree, replace(FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2)[1] == 1


def _rows_and_reported_lines(scan: Scan, path: str = "app/use.js") -> tuple[list[int], list[int]]:
    file = f"frontend/{path}"
    rows = sorted(c["line"] for c in scan.calls if c["file"] == file)
    return rows, sorted({cast("int", p.line) for p in scan.problems if p.file == file})


@pytest.mark.parametrize(
    ("use", "line"),
    [
        ('export function f(require) { return require("../lib/rj.js").default("/api/s"); }\n', 1),
        ('const require = (p) => p;\nexport const f = () => require("../lib/rj.js").default("/api/s");\n', 2),
        ('export const f = (require) => { const { default: g } = require("../lib/rj.js"); return g("/api/s"); };\n', 1),
        ('const r = require;\nexport const f = () => r("../lib/rj.js").default("/api/s");\n', 2),
        ('const a = 1, r = require;\nexport const f = () => r("../lib/rj.js");\n', 2),
        ('const r = /* c */ require;\nexport const f = () => r("../lib/rj.js");\n', 2),
        ('let r = require;\nexport const f = () => r("../lib/rj.js");\n', 2),
        ('var r = require;\nexport const f = () => r("../lib/rj.js");\n', 2),
        (
            (
                'import { createRequire } from "module";\nlet r = createRequire(import.meta.url);\n'
                'export const f = () => r("../lib/rj.js");\n'
            ),
            3,
        ),
        (
            (
                'import { createRequire as make } from "module";\nvar r = make(import.meta.url);\n'
                'export const f = () => r("../lib/rj.js");\n'
            ),
            3,
        ),
        ('export const f = (load) => load("../lib/rj.js");\n', 1),
    ],
)
def test_a_load_that_is_not_proven_is_reported_where_it_loads_a_default_client(
    scan_tree: Callable[..., Scan], use: str, line: int
) -> None:
    assert _rows_and_reported_lines(_default_scan(scan_tree, use)) == ([], [line])


@pytest.mark.parametrize(
    ("head", "loader", "lines"),
    [
        ("const require = (p) => p;", "require", [2]),
        ("const r = require;", "r", [2]),
        ("const load = (p) => p;", "load", []),
    ],
)
def test_a_bare_specifier_counts_only_for_require_and_its_alias(
    scan_tree: Callable[..., Scan], head: str, loader: str, lines: list[int]
) -> None:
    tree = {
        **DEFAULT_LIB,
        "tsconfig.json": ALIASED_TSCONFIG,
        "lib/hold.js": DEFAULT_LIB["lib/rj.js"],
        "app/use.js": f'{head}\nexport const f = () => {loader}("@holder");\n',
    }
    scan = scan_tree(tree, replace(FRONTEND, clients=ALIAS_CLIENTS))
    assert _rows_and_reported_lines(scan) == ([], lines)


@pytest.mark.parametrize(
    "head",
    [
        "",
        'import { createRequire } from "node:module";\nconst require = createRequire(import.meta.url);\n',
        'import { createRequire as make } from "node:module";\nconst require = make(import.meta.url);\n',
        'import * as m from "node:module";\nconst require = m.createRequire(import.meta.url);\n',
    ],
)
def test_a_proven_require_still_gives_its_row(scan_tree: Callable[..., Scan], head: str) -> None:
    use = head + 'export const f = () => require("../lib/rj.js").default("/api/x");\n'
    assert _rows_and_reported_lines(_default_scan(scan_tree, use)) == ([use.count("\n")], [])


@pytest.mark.parametrize(
    "use",
    [
        "const r = require;\nexport const f = () => register(r);\n",
        "export const f = () => register(require);\n",
        'export const f = () => require.resolve("../lib/rj.js");\n',
        'export const f = typeof require === "function" && require.main === module;\n',
        "export const m = factory(require, exports);\n",
        (
            "(function (root, factory) {\n"
            '  if (typeof define === "function" && define.amd) define(["require", "exports"], factory);\n'
            '  else if (typeof exports === "object") factory(require, exports);\n'
            "})(this, function (require, exports) {\n"
            '  const dep = require("../lib/other.js");\n'
            "  exports.a = dep.a;\n"
            "});\n"
        ),
        'export const e = () => window.require("electron");\n',
        'export const g = (rule) => rule.require("../lib/rj.js");\n',
        "export const h = (o) => { o.require = true; };\n",
        "export const i = (need, f) => f({ require: need });\n",
        'require = (function outer(modules) { return (name) => modules[name]; })({});\nrequire("../lib/other.js");\n',
        (
            'var __require = ((x) => (typeof require !== "undefined" ? require : x))((x) => x);\n'
            'var fs = __require("fs");\n'
            'var p = __require("../lib/other.js");\n'
        ),
        "exports.requestJson = (u) => u;\n",
        (
            'export const j = () => {\n  navigate("./api");\n  navigate("..");\n  join("../lib", "x");\n'
            '  readFileSync("../lib/rj.js");\n  resolve("../lib/rj.js");\n};\n'
        ),
        'export const k = ({ load }) => load("../lib/rj.js");\n',
        'export const l = (go) => {\n  go(".");\n  go("..");\n};\n',
    ],
)
def test_code_that_loads_no_client_is_no_diagnostic(scan_tree: Callable[..., Scan], use: str) -> None:
    assert _rows_and_reported_lines(_default_scan(scan_tree, use)) == ([], [])


@pytest.mark.parametrize(
    ("use", "rows", "reported"),
    [
        ('const api = require("../lib/api.js");\nexport const f = () => api.requestJson("/api/x");\n', [2], []),
        ('const { requestJson } = require("../lib/api.js");\nexport const f = () => requestJson("/api/x");\n', [2], []),
        ('import { requestJson } from "../lib/api.js";\nexport const f = () => requestJson("/api/x");\n', [2], []),
        ('const plain = require("../lib/plain.js");\nexport const f = () => plain.a;\n', [], []),
    ],
)
def test_a_typescript_caller_of_a_commonjs_module(
    scan_tree: Callable[..., Scan], use: str, rows: list[int], reported: list[int]
) -> None:
    tree = {**API_MODULE_TREE, "lib/plain.js": "module.exports = { a: 1 };\n", "app/use.ts": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _rows_and_reported_lines(scan, "app/use.ts") == (rows, reported)


API_MODULE_TREE = {"lib/request-json.js": ALIAS_REQUEST_JSON, "lib/api.js": MEMBER_API}


def _member_scan(scan_tree: Callable[..., Scan], use: str) -> Scan:
    return scan_tree({**API_MODULE_TREE, "app/use.js": use}, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))


@pytest.mark.parametrize(
    "use",
    [
        (
            'const c = require("../lib/api.js");\nconst set = () => { c.requestJson = (u) => u; };\n'
            'export const f = () => c.requestJson("/api/x");\n'
        ),
        (
            'import * as c from "../lib/api.js";\nc.requestJson = (u) => u;\n'
            'export const f = () => c.requestJson("/api/x");\n'
        ),
        (
            'const c = await import("../lib/api.js");\nc.requestJson = (u) => u;\n'
            'export const f = () => c.requestJson("/api/x");\n'
        ),
    ],
)
def test_a_member_of_a_module_the_file_rewrites_is_reported(scan_tree: Callable[..., Scan], use: str) -> None:
    rows, reported = _rows_and_reported_lines(_member_scan(scan_tree, use))
    assert rows == []
    assert 3 in reported


@pytest.mark.parametrize(
    "use",
    [
        'const c = require("../lib/api.js");\nc.other = 1;\nexport const f = () => c.requestJson("/api/x");\n',
        (
            'const c = require("../lib/api.js");\nconst d = {};\nd.requestJson = 1;\n'
            'export const f = () => c.requestJson("/api/x");\n'
        ),
        'const c = require("../lib/api.js");\nexport const f = () => c.requestJson("/api/x");\n',
    ],
)
def test_a_write_to_another_member_or_object_leaves_the_row(scan_tree: Callable[..., Scan], use: str) -> None:
    scan = _member_scan(scan_tree, use)
    assert _outcomes(scan, "app/use.js", use.count("\n"))[0] == ["/api/x"]


@pytest.mark.parametrize(
    "use",
    [
        'declare var require: any;\nexport const f = () => require("../lib/rj.js").default("/api/x");\n',
        (
            "declare function require(id: string): any;\n"
            'export const f = () => require("../lib/rj.js").default("/api/x");\n'
        ),
        (
            "declare global { function require(id: string): any; }\n"
            'export const f = () => require("../lib/rj.js").default("/api/x");\n'
        ),
    ],
)
def test_a_declared_ambient_require_is_the_loader(scan_tree: Callable[..., Scan], use: str) -> None:
    scan = scan_tree({**DEFAULT_LIB, "app/use.ts": use}, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.ts", 2) == (["/api/x"], 0)


@pytest.mark.parametrize(
    "write",
    [
        "(c as any).requestJson = fake;",
        "c!.requestJson = fake;",
        "(c satisfies object).requestJson = fake;",
        "delete (c as any).requestJson;",
        "(<any>c.requestJson) = fake;",
    ],
)
def test_a_member_written_through_a_typescript_cast_gives_no_row(scan_tree: Callable[..., Scan], write: str) -> None:
    use = f'import * as c from "../lib/api.js";\n{write}\nexport const f = () => c.requestJson("/api/x");\n'
    scan = scan_tree({**API_MODULE_TREE, "app/use.ts": use}, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    rows, reported = _rows_and_reported_lines(scan, "app/use.ts")
    assert rows == []
    assert 3 in reported


API_CLIENT = (
    "export class ApiClient {\n  getJson(url: string) {\n    return fetch(url);\n  }\n}\n"
    "export function make() {\n  return new ApiClient();\n}\nexport const shared = new ApiClient();\n"
)
API_CLIENT_SPEC = ClientSpec(
    kind="method", module="frontend/lib/api-client.ts", export="ApiClient", member="getJson", url_arg=0
)
HOLDER_HEAD = 'import { ApiClient, make } from "../lib/api-client";\n'
FUNCTIONS_HEAD = 'import * as api from "../lib/request-json.js";\n'


@pytest.mark.parametrize(
    ("name", "use"),
    [
        (
            "use.ts",
            HOLDER_HEAD + "const container: { api?: ApiClient } = {};\ncontainer.api = make();\n"
            'container.api.getJson("/api/users");\n',
        ),
        (
            "use.ts",
            HOLDER_HEAD + "export function f(ctx: { api?: ApiClient }) {\n  ctx.api = ctx.api ?? new ApiClient();\n"
            '  return ctx.api.getJson("/api/users");\n}\n',
        ),
        (
            "use.ts",
            HOLDER_HEAD + "class Reg {\n  static api: ApiClient;\n}\nReg.api = make();\n"
            'Reg.api.getJson("/api/users");\n',
        ),
        (
            "use.ts",
            HOLDER_HEAD + "declare const window: { api: ApiClient };\nwindow.api = make();\n"
            'window.api.getJson("/api/users");\n',
        ),
        (
            "use.ts",
            HOLDER_HEAD + 'const c = new ApiClient();\nc.getJson = c.getJson.bind(c);\nc.getJson("/api/users");\n',
        ),
        (
            "use.js",
            HOLDER_HEAD + 'const c = new ApiClient();\nc.getJson = c.getJson.bind(c);\nc.getJson("/api/users");\n',
        ),
        ("use.js", FUNCTIONS_HEAD + 'const s = {};\ns.api = api;\ns.api.requestJson("/api/users");\n'),
        ("use.js", 'exports.api = require("../lib/request-json.js");\nexports.api.requestJson("/api/users");\n'),
        (
            "use.js",
            'const m = require("../lib/holder.js");\nm.api = m.api || {};\nm.api.requestJson("/api/users");\n',
        ),
        (
            "use.ts",
            (
                'import * as lib from "../lib/api-client";\nlib.shared.getJson = lib.shared.getJson.bind(lib.shared);\n'
                'lib.shared.getJson("/api/users");\n'
            ),
        ),
    ],
    ids=[
        "container",
        "context",
        "static",
        "window",
        "bind-ts",
        "bind-js",
        "namespace",
        "exports",
        "module-object",
        "held",
    ],
)
def test_a_write_to_an_object_that_holds_the_client_leaves_the_row(
    scan_tree: Callable[..., Scan], name: str, use: str
) -> None:
    tree = {
        "lib/request-json.js": ALIAS_REQUEST_JSON,
        "lib/api-client.ts": API_CLIENT,
        "lib/holder.js": 'exports.api = require("./request-json.js");\n',
        f"app/{name}": use,
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(*ALIAS_CLIENTS, API_CLIENT_SPEC)))
    line = next(n for n, text in enumerate(use.splitlines(), 1) if '"/api/users"' in text)
    assert scan.paths(f"app/{name}", line) == ["/api/users"]
    assert line not in _rows_and_reported_lines(scan, f"app/{name}")[1]


OWN_HEAD = 'const { requestJson } = require("./request-json.js");\n'


def _own_scan(scan_tree: Callable[..., Scan], body: str) -> Scan:
    tree = {"lib/request-json.js": ALIAS_REQUEST_JSON, "lib/own.js": OWN_HEAD + body}
    return scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))


@pytest.mark.parametrize(
    ("defines", "calls"),
    [("exports", "exports"), ("module.exports", "module.exports"), ("exports", "module.exports")],
)
def test_a_module_calling_its_own_export_gives_a_row(scan_tree: Callable[..., Scan], defines: str, calls: str) -> None:
    body = f'{defines}.requestJson = requestJson;\nexports.f = () => {calls}.requestJson("/api/x");\n'
    scan = _own_scan(scan_tree, body)
    assert scan.paths("lib/own.js", 3) == ["/api/x"]


# What tsc 7.1 emits, as CommonJS, for `export const requestJson = base` and a call of it in the same file.
TSC_OWN = """\
"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
exports.load = exports.requestJson = void 0;
const request_json_1 = require("./request-json.js");
exports.requestJson = request_json_1.requestJson;
const load = () => (0, exports.requestJson)("/api/comma");
exports.load = load;
exports.direct = () => exports.requestJson("/api/direct");
"""


def test_tscs_void_placeholder_does_not_count_as_a_write(scan_tree: Callable[..., Scan]) -> None:
    tree = {"lib/request-json.js": ALIAS_REQUEST_JSON, "lib/own.js": TSC_OWN}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert scan.paths("lib/own.js", 8) == ["/api/direct"]
    # `(0, exports.f)(…)` gives no row for any client, so it stays a reference that is not called.
    assert 6 in _rows_and_reported_lines(scan, "lib/own.js")[1]


OWN_EXPORT = OWN_HEAD + "exports.requestJson = requestJson;\n"
REQUIRE_OWN = 'const { requestJson } = require("../lib/own.js");\nrequestJson("/api/x");\n'


def _own_export_scan(
    scan_tree: Callable[..., Scan], own: str, use: str = REQUIRE_OWN, extra: dict[str, str] | None = None
) -> Scan:
    tree = {"lib/request-json.js": ALIAS_REQUEST_JSON, "lib/own.js": own, "app/use.js": use, **(extra or {})}
    return scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))


@pytest.mark.parametrize("unset", ["undefined", "void 0"])
@pytest.mark.parametrize(
    "write",
    [
        "exports.off = () => {{ exports.requestJson = {0}; }};",
        "exports.requestJson = {0};",
        "if (window.off) exports.requestJson = {0};",
        "window.off && (exports.requestJson = {0});",
    ],
    ids=["function", "top-level", "branch", "and"],
)
def test_an_own_export_unset_after_its_value_is_reported_where_it_is_called(
    scan_tree: Callable[..., Scan], write: str, unset: str
) -> None:
    scan = _own_export_scan(scan_tree, OWN_EXPORT + write.format(unset) + "\n")
    assert _rows_and_reported_lines(scan) == ([], [2])


@pytest.mark.parametrize("unset", ["undefined", "void 0"])
def test_a_file_calling_its_own_export_after_unsetting_it_gives_no_row(
    scan_tree: Callable[..., Scan], unset: str
) -> None:
    body = f'exports.requestJson = {unset};\nexports.requestJson("/api/own");\n'
    scan = _own_export_scan(scan_tree, OWN_EXPORT + body)
    assert _rows_and_reported_lines(scan, "lib/own.js")[0] == []


@pytest.mark.parametrize(
    "placeholder",
    [
        "exports.requestJson = void 0;",
        "exports.load = exports.requestJson = void 0;",
        "exports.requestJson = void 0;\nexports.requestJson = undefined;",
        "let held = exports.requestJson = void 0;",
        "(exports.requestJson = void 0);",
        "(exports.requestJson = void 0), (exports.other = void 0);",
    ],
    ids=["one", "chained", "two", "declaration", "parenthesized", "comma-list"],
)
def test_a_placeholder_before_an_own_exports_value_leaves_its_row(
    scan_tree: Callable[..., Scan], placeholder: str
) -> None:
    scan = _own_export_scan(scan_tree, f"{OWN_HEAD}{placeholder}\nexports.requestJson = requestJson;\n")
    assert _rows_and_reported_lines(scan) == ([2], [])


# Ways a file takes `requestJson` from `lib/own.js` as a member, each calling it on line 2.
MEMBER_IMPORTS = {
    "held": 'const o = require("../lib/own.js");\no.requestJson("/api/x");\n',
    "inline": '\nrequire("../lib/own.js").requestJson("/api/x");\n',
    "namespace": 'import * as ns from "../lib/own.js";\nns.requestJson("/api/x");\n',
    "default-import": 'import o from "../lib/own.js";\no.requestJson("/api/x");\n',
    "re-export": 'const { requestJson } = require("../lib/re.js");\nrequestJson("/api/x");\n',
}
RE_EXPORT = {"lib/re.js": 'exports.requestJson = require("./own.js").requestJson;\n'}
OFF = "exports.off = () => {{ exports.requestJson = {0}; }};\n"


@pytest.mark.parametrize(
    "use",
    [
        *MEMBER_IMPORTS.values(),
        'const { requestJson } = await import("../lib/own.js");\nrequestJson("/api/x");\n',
        'const o = require("../lib/own.js"); const { requestJson } = o;\nrequestJson("/api/x");\n',
    ],
    ids=[*MEMBER_IMPORTS, "await-import", "held-then-destructured"],
)
@pytest.mark.parametrize("unset", ["undefined", "void 0"])
def test_an_importer_of_an_export_set_to_undefined_is_reported(
    scan_tree: Callable[..., Scan], use: str, unset: str
) -> None:
    scan = _own_export_scan(scan_tree, OWN_EXPORT + OFF.format(unset), use, RE_EXPORT)
    assert _rows_and_reported_lines(scan) == ([], [2])


@pytest.mark.parametrize("unset", ["undefined", "void 0"])
@pytest.mark.parametrize(
    "write",
    [OFF, "if (window.off) exports.requestJson = {0};\n"],
    ids=["function", "branch"],
)
def test_an_own_call_counts_an_unset_in_a_function_or_branch_also_before_the_value(
    scan_tree: Callable[..., Scan], write: str, unset: str
) -> None:
    own = OWN_HEAD + write.format(unset) + 'exports.requestJson = requestJson;\nexports.requestJson("/api/own");\n'
    scan = _own_export_scan(scan_tree, own)
    assert _rows_and_reported_lines(scan, "lib/own.js")[0] == []


@pytest.mark.parametrize("unset", ["undefined", "void 0"])
def test_an_unset_under_an_unreadable_key_counts_for_every_own_call(scan_tree: Callable[..., Scan], unset: str) -> None:
    own = OWN_EXPORT + f'exports[String(window.name)] = {unset};\nexports.requestJson("/api/own");\n'
    scan = _own_export_scan(scan_tree, own)
    assert _rows_and_reported_lines(scan, "lib/own.js")[0] == []


# Writes before the value that only running the file would place before or after it.
BEFORE_THE_VALUE = {
    "function": OFF,
    "branch": "if (window.off) exports.requestJson = {0};\n",
    "iife": "(() => {{ exports.requestJson = {0}; }})();\n",
    "and": "window.off && (exports.requestJson = {0});\n",
    "or-around-a-comma-list": "window.off || (window.log, exports.requestJson = {0});\n",
    "nullish": "window.off ?? (exports.requestJson = {0});\n",
}


@pytest.mark.parametrize("unset", ["undefined", "void 0"])
@pytest.mark.parametrize("write", BEFORE_THE_VALUE.values(), ids=BEFORE_THE_VALUE)
def test_an_importer_is_reported_for_an_unset_before_the_value(
    scan_tree: Callable[..., Scan], write: str, unset: str
) -> None:
    scan = _own_export_scan(scan_tree, OWN_HEAD + write.format(unset) + "exports.requestJson = requestJson;\n")
    assert _rows_and_reported_lines(scan) == ([], [2])


@pytest.mark.parametrize("unset", ["undefined", "void 0"])
def test_an_importer_keeps_its_row_for_an_unreadable_key(scan_tree: Callable[..., Scan], unset: str) -> None:
    scan = _own_export_scan(scan_tree, OWN_EXPORT + f"exports[String(window.name)] = {unset};\n")
    assert _rows_and_reported_lines(scan) == ([2], [])


@pytest.mark.parametrize("unset", ["undefined", "void 0"])
def test_an_importer_is_reported_where_only_a_later_value_is_the_client(
    scan_tree: Callable[..., Scan], unset: str
) -> None:
    own = "const other = (u) => u;\nexports.requestJson = other;\n" + "exports.requestJson = requestJson;\n"
    scan = _own_export_scan(scan_tree, OWN_HEAD + own + f"exports.requestJson = {unset};\n")
    assert _rows_and_reported_lines(scan) == ([], [2])


def _reads_the_default_of(other: str, writes: int) -> str:
    lines = [f'if (window.x{i}) exports.default = require("./{other}.js").default;\n' for i in range(writes)]
    return "".join(lines)


# Nothing is followed from one export to another, so exports that read each other are reported at once. Following each
# value at every level outlasts the timeout set here.
@pytest.mark.parametrize(
    "files",
    [
        {"a": "exports.default = exports.default;\n" * 8},
        {"a": _reads_the_default_of("b", 400), "b": _reads_the_default_of("a", 400)},
        {
            "a": _reads_the_default_of("b", 12),
            "b": _reads_the_default_of("a", 12) + OWN_HEAD + "exports.default = requestJson;\n",
        },
    ],
    ids=["itself", "each-other", "each-other-and-a-client"],
)
def test_exports_that_read_each_other_are_reported(
    scan_tree: Callable[..., Scan], monkeypatch: pytest.MonkeyPatch, files: dict[str, str]
) -> None:
    monkeypatch.setattr(ts_bridge, "ROUTES_TIMEOUT_S", 30.0)
    tree = {f"lib/{name}.js": body + "exports.default = undefined;\n" for name, body in files.items()}
    use = 'const d = require("../lib/a.js");\nd.default("/api/x");\n'
    scan = scan_tree({**DEFAULT_LIB, **tree, "app/use.js": use}, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _rows_and_reported_lines(scan) == ([], [2])


VALUES_HEAD = (
    'const { requestJson: real } = require("./request-json.js");\n'
    'const { send: sent } = require("./other.js");\n'
    "function declared(u) { return u; }\nclass Declared {}\n"
    "const arrow = (u) => u;\nconst held = function (u) { return u; };\nconst Klass = class {};\n"
    "const api = {};\nconst made = make();\nconst alias = declared;\nlet loose = (u) => u;\n"
)
# Values that can only be the file's own, and values that may be a client.
OWN_VALUES = {
    "function": "exports.requestJson = function (u) { return u; };",
    "arrow": "exports.requestJson = async (u) => u;",
    "class": "exports.requestJson = class {};",
    "string": 'exports.requestJson = "/api";',
    "number": "exports.requestJson = 1;",
    "boolean": "exports.requestJson = false;",
    "null": "exports.requestJson = null;",
    "object": "exports.requestJson = { get: declared };",
    "array": "exports.requestJson = [declared];",
    "parenthesized": "exports.requestJson = (declared);",
    "chain": "exports.other = exports.requestJson = declared;",
    "declared-function": "exports.requestJson = declared;",
    "declared-class": "exports.requestJson = Declared;",
    "const-arrow": "exports.requestJson = arrow;",
    "const-function": "exports.requestJson = held;",
    "const-class": "exports.requestJson = Klass;",
}
OTHER_VALUES = {
    "client": "exports.requestJson = real;",
    "required": 'exports.requestJson = require("./other.js");',
    "required-member": 'exports.requestJson = require("./other.js").send;',
    "destructured": "exports.requestJson = sent;",
    "another-export": "exports.requestJson = exports.other;",
    "parameter": "exports.set = (given) => { exports.requestJson = given; };",
    "call": "exports.requestJson = make();",
    "const-call": "exports.requestJson = made;",
    "const-name": "exports.requestJson = alias;",
    "const-object": "exports.requestJson = api;",
    "let": "exports.requestJson = loose;",
    "member": "exports.requestJson = window.send;",
    "new": "exports.requestJson = new Declared();",
    "conditional": "exports.requestJson = window.on ? declared : arrow;",
    "itself": 'const { requestJson: again } = require("./own.js");\nexports.requestJson = again;',
    "another-scripts-function": "exports.requestJson = send;",
}
# A static import is decided before this rule, so it is no place for it.
TAKES = {"destructured": REQUIRE_OWN, "member": MEMBER_IMPORTS["held"]}


@pytest.mark.parametrize("use", TAKES.values(), ids=TAKES)
@pytest.mark.parametrize(
    ("write", "reported"),
    [*((w, []) for w in OWN_VALUES.values()), *((w, [2]) for w in OTHER_VALUES.values())],
    ids=[*OWN_VALUES, *OTHER_VALUES],
)
def test_an_unset_export_is_reported_unless_its_values_are_its_own(
    scan_tree: Callable[..., Scan], write: str, reported: list[int], use: str
) -> None:
    own = VALUES_HEAD + write + "\nexports.requestJson = undefined;\n"
    others = {"lib/other.js": "exports.send = (u) => u;\n", "lib/global.js": "function send(u) { return u; }\n"}
    scan = _own_export_scan(scan_tree, own, use, others)
    assert _rows_and_reported_lines(scan) == ([], reported)


CLIENT_IMPL = "async function impl(url) { return (await fetch(url)).json(); }\nexports.requestJson = impl;\n"
SENT = 'const {{ send: requestJson }} = require("../lib/{}.js");\nrequestJson("/api/x");\n'
FROM_IMPL = 'export { requestJson } from "./impl.js";\n'
INLINE_CLIENT = "exports.requestJson = async function (url) { return (await fetch(url)).json(); };\n"


@pytest.mark.parametrize(
    ("files", "use", "reported"),
    [
        (
            {"lib/request-json.js": CLIENT_IMPL + "exports.send = (u) => impl(u);\nexports.send = undefined;\n"},
            SENT.format("request-json"),
            [2],
        ),
        (
            {
                "lib/request-json.js": FROM_IMPL,
                "lib/impl.js": CLIENT_IMPL + "exports.send = impl;\nexports.send = undefined;\n",
            },
            SENT.format("impl"),
            [2],
        ),
        (
            {"lib/request-json.js": FROM_IMPL, "lib/impl.js": INLINE_CLIENT + "exports.requestJson = undefined;\n"},
            'const o = require("../lib/impl.js");\no.requestJson("/api/x");\n',
            [2],
        ),
        (
            {
                "lib/request-json.js": FROM_IMPL,
                "lib/impl.js": CLIENT_IMPL
                + "function other(u) { return u; }\nexports.send = other;\nexports.send = undefined;\n",
            },
            SENT.format("impl"),
            [],
        ),
    ],
    ids=["in-a-clients-module", "the-client-by-name", "the-client-written-there", "another-function-beside-the-client"],
)
def test_an_unset_export_that_may_hold_a_configured_client_is_reported(
    scan_tree: Callable[..., Scan], files: dict[str, str], use: str, reported: list[int]
) -> None:
    scan = scan_tree({**files, "app/use.js": use}, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _rows_and_reported_lines(scan) == ([], reported)


# The unset names an export of the file; a property of the same name, though it too becomes one, is not written to it.
def test_an_unset_export_does_not_count_against_a_property_of_its_name(scan_tree: Callable[..., Scan]) -> None:
    own = (
        "function declared(u) { return u; }\nexports.requestJson = declared;\nexports.requestJson = undefined;\n"
        "function box() {}\nbox.requestJson = window.send;\nmodule.exports = box;\n"
    )
    scan = _own_export_scan(scan_tree, own)
    assert _rows_and_reported_lines(scan) == ([], [])


@pytest.mark.parametrize("unset", ["undefined", "void 0"])
def test_a_modules_own_function_set_to_undefined_is_not_reported(scan_tree: Callable[..., Scan], unset: str) -> None:
    own = "function requestJson(u) { return u; }\nexports.requestJson = requestJson;\n" + OFF.format(unset)
    scan = _own_export_scan(scan_tree, own)
    assert _rows_and_reported_lines(scan) == ([], [])


UNMARKED = 'const { requestJson } = require("./request-json.js");\nexports.default = requestJson;\n'
MARKED = 'Object.defineProperty(exports, "__esModule", { value: true });\n' + UNMARKED
DEFAULT_IMPORTS = [
    'import * as ns from "../lib/x.js";\nns.default("/api/x");\n',
    'import * as ns from "../lib/x.js";\nconst { default: requestJson } = ns;\nrequestJson("/api/x");\n',
    'const m = await import("../lib/x.js");\nm.default("/api/x");\n',
    'const { default: requestJson } = await import("../lib/x.js");\nrequestJson("/api/x");\n',
    'import("../lib/x.js").then((m) => m.default("/api/x"));\nexport {};\n',
    'import("../lib/x.js").then(({ default: requestJson }) => requestJson("/api/x"));\nexport {};\n',
]


@pytest.mark.parametrize("use", DEFAULT_IMPORTS)
@pytest.mark.parametrize(
    ("library", "called"),
    [
        (UNMARKED, False),
        ('exports.default = require("./request-json.js").requestJson;\n', False),
        (MARKED, True),
        (
            (
                'import { requestJson } from "./request-json.js";\nexport default requestJson;\n'
                'if (typeof module !== "undefined") module.exports = requestJson;\n'
            ),
            True,
        ),
    ],
    ids=["unmarked", "unmarked-reexport", "esmodule", "hybrid"],
)
def test_an_imported_default_is_the_exports_member_only_for_a_marked_file(
    scan_tree: Callable[..., Scan], library: str, called: bool, use: str
) -> None:
    # `.default` is read only where some client is a default export, as `lib/rj.js` makes this one.
    scan = scan_tree(
        {**DEFAULT_LIB, "lib/x.js": library, "app/use.js": use}, replace(JS_FRONTEND, clients=ALIAS_CLIENTS)
    )
    line = next(n for n, text in enumerate(use.splitlines(), 1) if "/api/x" in text)
    assert _rows_and_reported_lines(scan) == (([line], []) if called else ([], [line]))
    assert [
        p.message
        for p in scan.problems
        if p.file == "frontend/lib/x.js" and "client_reference_not_called" not in p.message
    ] == []


# `lib/d.js` writes `exports.default` with no `__esModule`, and `lib/lib.js` hands it on under a name.
MEMBER_USES = [
    'import * as lib from "../lib/lib.js";\nlib.users.default("/api/x");\n',
    'import * as lib from "../lib/lib.js";\nconst { default: requestJson } = lib.users;\nrequestJson("/api/x");\n',
    'import * as lib from "../lib/lib.js";\nconst users = lib.users;\nusers.default("/api/x");\n',
    'const lib = await import("../lib/lib.js");\nlib.users.default("/api/x");\n',
    'import("../lib/lib.js").then((lib) => lib.users.default("/api/x"));\nexport {};\n',
]


@pytest.mark.parametrize("use", MEMBER_USES)
@pytest.mark.parametrize(
    ("holder", "called"),
    [('export const users = require("./d.js");\n', True), ('export * as users from "./d.js";\n', False)],
    ids=["require", "namespace"],
)
def test_a_member_of_a_namespace_holds_what_its_own_declaration_loads(
    scan_tree: Callable[..., Scan], holder: str, called: bool, use: str
) -> None:
    tree = {**DEFAULT_LIB, "lib/d.js": UNMARKED, "lib/lib.js": holder, "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    line = next(n for n, text in enumerate(use.splitlines(), 1) if "/api/x" in text)
    assert _rows_and_reported_lines(scan) == (([line], []) if called else ([], [line]))


AXIOS_JS = 'import axios from "axios";\nexport const api = axios.create({});\nexport default api;\n'
OWN_DEFAULTS = {
    "plain": (
        'const { series } = require("gulp");\nconst build = (cb) => cb();\nexports.build = build;\n'
        "exports.default = series(build);\n"
    ),
    "object": 'exports.default = { a: 1 };\nexports["default"] = 1;\nmodule.exports = exports.default;\n',
    "assigned-over": "const main = () => 1;\nexports = module.exports = main;\nexports.default = main;\n",
    "tsc": '"use strict";\nObject.defineProperty(exports, "__esModule", { value: true });\nexports.default = void 0;\n'
    "const options = { a: 1 };\nexports.default = options;\n",
    "babel": (
        '"use strict";\nObject.defineProperty(exports, "__esModule", { value: true });\n'
        "exports.default = void 0;\n"
        "const options = { a: 1 };\nvar _default = exports.default = options;\n"
    ),
}


@pytest.mark.parametrize("body", OWN_DEFAULTS.values(), ids=OWN_DEFAULTS)
def test_a_files_own_default_is_no_client_of_another(scan_tree: Callable[..., Scan], body: str) -> None:
    tree = {
        "lib/api.js": AXIOS_JS,
        "app/a.js": 'import api from "../lib/api.js";\napi.get("/api/ok");\n',
        "gulpfile.js": body,
    }
    clients = (FETCH_SPEC, ClientSpec(kind="instance", module="frontend/lib/api.js", export="api", base_path=""))
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=clients))
    assert scan.paths("app/a.js", 2) == ["/api/ok"]
    assert scan.problems == []


@pytest.mark.parametrize(
    "define",
    [
        "exports.default = requestJson;",
        'exports["default"] = requestJson;',
        "exports.default = void 0;\nexports.default = requestJson;",
        "module.exports.default = requestJson;",
        'exports.default = require("./request-json.js").requestJson;',
    ],
)
def test_a_module_calling_its_own_default_gives_a_row(scan_tree: Callable[..., Scan], define: str) -> None:
    target = "module.exports" if define.startswith("module") else "exports"
    body = OWN_HEAD + f'{define}\nexports.f = () => {target}.default("/api/x");\n'
    scan = scan_tree({**DEFAULT_LIB, "lib/own.js": body}, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert scan.paths("lib/own.js", body.count("\n")) == ["/api/x"]


@pytest.mark.parametrize("own", ["exports", "module.exports"])
def test_a_files_write_and_read_of_its_own_default_add_no_diagnostic(scan_tree: Callable[..., Scan], own: str) -> None:
    body = OWN_HEAD + f"{own}.default = requestJson;\nregister({own}.default);\n"
    scan = scan_tree({**DEFAULT_LIB, "lib/own.js": body}, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    reported = [
        (p.line, "client_reference_not_called" in p.message) for p in scan.problems if p.file == "frontend/lib/own.js"
    ]
    assert reported == [(2, True)]


def test_a_name_destructured_from_the_files_own_exports_that_nothing_lists_is_reported(
    scan_tree: Callable[..., Scan],
) -> None:
    body = (
        'Object.assign(exports, require("./request-json.js"));\nconst { requestJson } = exports;\n'
        'requestJson("/api/x");\n'
    )
    tree = {"lib/request-json.js": ALIAS_REQUEST_JSON, "lib/own.js": body}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _rows_and_reported_lines(scan, "lib/own.js") == ([], [3])


def test_a_write_through_one_functions_module_counts_for_every_reader(scan_tree: Callable[..., Scan]) -> None:
    body = 'function f{n}(other) {{\n  const m = require("../lib/own.js");\n{write}  m.requestJson("/api/{n}");\n}}\n'
    own = OWN_HEAD + "exports.requestJson = requestJson;\n"
    use = body.format(n=1, write="  m.requestJson = other;\n") + body.format(n=2, write="") + "module.exports = {};\n"
    tree = {"lib/request-json.js": ALIAS_REQUEST_JSON, "lib/own.js": own, "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    rows, reported = _rows_and_reported_lines(scan)
    assert rows == []
    assert {4, 8} <= set(reported)


@pytest.mark.parametrize(
    ("use", "reported"),
    [
        ("{read};\n", False),
        ("if ({read}) {{}}\n", False),
        ('const has = !{read} || typeof {read} === "function";\n', False),
        ("const same = {read} === null ? 1 : 2;\n", False),
        ("register({read});\n", True),
        ("module.exports = {read};\n", True),
        ("const size = {read}.length;\n", True),
    ],
)
def test_an_unreadable_default_is_reported_only_where_it_goes_somewhere(
    scan_tree: Callable[..., Scan], use: str, reported: bool
) -> None:
    line = use.format(read='require("../lib/cfg.js").default')
    tree = {**DEFAULT_LIB, "lib/cfg.js": 'module.exports = require("some-preset");\n', "app/use.js": line}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _rows_and_reported_lines(scan) == ([], [1] if reported else [])


_RELAYED_TAKES = {
    "require": 'const m = require("../lib/date.js");\n(m.default || m)("2020");\n',
    "import": 'import * as m from "../lib/date.js";\n(m.default || m)("2020");\n',
}


@pytest.mark.parametrize("take", _RELAYED_TAKES)
@pytest.mark.parametrize(
    "files",
    [
        {"lib/date.js": 'module.exports = require("dayjs");\n'},
        {"lib/date.js": 'module.exports = require("@day/js/locale");\n'},
        {
            "lib/date.js": 'module.exports = require("./day.js");\n',
            "lib/day.js": 'module.exports = require("dayjs");\n',
        },
    ],
)
def test_a_module_that_hands_on_a_package_is_no_client(
    scan_tree: Callable[..., Scan], take: str, files: dict[str, str]
) -> None:
    manifest = '{"dependencies":{"dayjs":"1","@day/js":"1"}}\n'
    tree = {**DEFAULT_LIB, **files, "package.json": manifest, "app/use.js": _RELAYED_TAKES[take]}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _rows_and_reported_lines(scan) == ([], [])


@pytest.mark.parametrize("package", ["axios", "axios/dist/node/axios.cjs", "@acme/api", "@acme/api/v2"])
def test_a_module_that_hands_on_a_package_with_requests_of_its_own_is_reported(
    scan_tree: Callable[..., Scan], package: str
) -> None:
    clients = (*ALIAS_CLIENTS, ClientSpec(kind="instance", package="@acme/api", export="default", base_path="/api"))
    tree = {
        **DEFAULT_LIB,
        "lib/date.js": f'module.exports = require("{package}");\n',
        "package.json": '{"dependencies":{"axios":"1","@acme/api":"1"}}\n',
        "app/use.js": 'require("../lib/date.js").default("/api/x");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=clients))
    assert _rows_and_reported_lines(scan) == ([], [1])


_SENDER = "exports.default = function send(url) { return fetch(url); };\n"
_HANDS_DAYJS = {"lib/date.js": 'module.exports = require("dayjs");\n'}
_CALL_DEFAULT = 'require("../lib/date.js").default("/api/x");\n'


@pytest.mark.parametrize(
    "files",
    [
        {
            **_HANDS_DAYJS,
            "app/use.js": 'const m = require("../lib/date.js");\nm.default = require("../lib/rj.js").default;\n'
            'm.default("/api/x");\n',
        },
        {
            **_HANDS_DAYJS,
            "lib/set.js": 'require("./date.js").default = require("./rj.js").default;\n',
            "app/use.js": 'require("../lib/set.js");\n\n' + _CALL_DEFAULT,
        },
        {
            **_HANDS_DAYJS,
            "lib/set.js": 'Object.assign(require("./date.js"), { default: require("./rj.js").default });\n',
            "app/use.js": 'require("../lib/set.js");\n\n' + _CALL_DEFAULT,
        },
        {
            "lib/install.js": 'module.exports = (mod) => { mod.exports = require("./send.js"); };\n',
            "lib/send.js": _SENDER,
            "lib/date.js": 'module.exports = require("dayjs");\nrequire("./install.js")(module);\n',
            "app/use.js": "\n\n" + _CALL_DEFAULT,
        },
        {
            "lib/w.js": 'const { default: f } = require("./rj.js");\nmodule.exports = { default: f };\n',
            "lib/date.js": 'Object.assign(require("dayjs"), require("./w.js"));\nmodule.exports = require("dayjs");\n',
            "app/use.js": "\n\n" + _CALL_DEFAULT,
        },
    ],
)
def test_a_handed_on_package_that_the_program_may_change_is_reported(
    scan_tree: Callable[..., Scan], files: dict[str, str]
) -> None:
    tree = {**DEFAULT_LIB, "package.json": '{"dependencies":{"dayjs":"1"}}\n', **files}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert 3 in _rows_and_reported_lines(scan)[1]


@pytest.mark.parametrize(
    "files",
    [
        {
            "lib/set.js": 'Object.assign(require("./date.js"), require("./api.js"));\n',
            "app/use.js": 'require("../lib/set.js");\nrequire("../lib/date.js").send("/api/x");\n',
        },
        {"app/use.js": '\nrequire("../lib/date.js").send("/api/x");\n'},
    ],
)
def test_a_named_member_of_a_handed_on_package_stays_reported(
    scan_tree: Callable[..., Scan], files: dict[str, str]
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="send", url_arg=0, init_arg=1)
    tree = {
        **_HANDS_DAYJS,
        "lib/api.js": "exports.send = function send(url) { return fetch(url); };\n",
        "package.json": '{"dependencies":{"dayjs":"1"}}\n',
        **files,
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert 2 in _rows_and_reported_lines(scan)[1]


def test_a_module_that_hands_on_a_client_module_gives_its_rows(scan_tree: Callable[..., Scan]) -> None:
    use = 'const m = require("../lib/on.js");\nm.default("/api/x");\n'
    tree = {**DEFAULT_LIB, "lib/on.js": 'module.exports = require("./rj.js");\n', "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _rows_and_reported_lines(scan) == ([2], [])


@pytest.mark.parametrize(
    "define",
    [
        "exports = module.exports = { requestJson };\nexports.requestJson = (u) => u;",
        "exports.requestJson = requestJson;\nexports.requestJson = (u) => u;",
        "exports.requestJson = requestJson;\ndelete module.exports.requestJson;",
    ],
)
def test_a_module_calling_an_export_it_rewrote_is_reported(scan_tree: Callable[..., Scan], define: str) -> None:
    body = f'{define}\nexports.f = () => exports.requestJson("/api/x");\n'
    rows, reported = _rows_and_reported_lines(_own_scan(scan_tree, body), "lib/own.js")
    assert rows == []
    assert body.count("\n") + 1 in reported


@pytest.mark.parametrize(
    "use",
    [
        "import h from lib/x.js;\nexport default h;\n",
        "import h from ./lib/x;\nexport default h;\n",
        "import h from a.b;\nexport default h;\n",
        "export { default } from a.b;\n",
    ],
)
def test_a_specifier_without_quotes_costs_no_other_file(scan_tree: Callable[..., Scan], use: str) -> None:
    ok = 'import q from "../lib/rj.js";\nexport const f = () => q("/api/x");\n'
    scan = scan_tree({**DEFAULT_LIB, "app/use.js": use, "app/ok.js": ok}, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert scan.paths("app/ok.js", 2) == ["/api/x"]
    assert [p for p in scan.problems if p.file == "frontend/app/ok.js"] == []


@pytest.mark.parametrize(
    "other",
    [
        "const pkg = { exports: [] };",
        "const { exports: listed } = pkg;",
        "[1].map((module) => ({ value: module }));",
        "function load(module) {\n  return module.exports;\n}",
        "for (const x of []) {\n  const exports = {};\n  exports.requestJson = x;\n}",
    ],
)
def test_a_name_that_is_not_the_commonjs_one_leaves_the_exports_readable(
    scan_tree: Callable[..., Scan], other: str
) -> None:
    api = f"{OWN_HEAD}{other}\nmodule.exports = {{ requestJson }};\n"
    use = 'const c = require("../lib/own.js");\nexport const f = () => c.requestJson("/api/x");\n'
    tree = {"lib/request-json.js": ALIAS_REQUEST_JSON, "lib/own.js": api, "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert scan.paths("app/use.js", 2) == ["/api/x"]
    assert _rows_and_reported_lines(scan)[1] == []


@pytest.mark.parametrize(
    "exports",
    [
        "module.exports = { requestJson: (u) => u };\n",
        "module.exports = ({ requestJson: function (u) { return u; } });\n",
        "module.exports = {\n  requestJson(u) {\n    return u;\n  },\n};\n",
        "module.exports = { 1: 2, other: 3 };\n",
    ],
)
def test_a_function_of_its_own_under_a_clients_name_is_no_client(scan_tree: Callable[..., Scan], exports: str) -> None:
    use = 'const c = require("../lib/own.js");\nexport const f = () => c.requestJson("/api/x");\n'
    tree = {"lib/request-json.js": ALIAS_REQUEST_JSON, "lib/own.js": exports, "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _rows_and_reported_lines(scan) == ([], [])


@pytest.mark.parametrize(
    ("export", "reported"), [("requestJson", ([2], [])), ("other", ([], [2]))], ids=["configured", "another-name"]
)
def test_a_function_written_in_a_clients_own_module_may_be_the_client(
    scan_tree: Callable[..., Scan], export: str, reported: tuple[list[int], list[int]]
) -> None:
    spec = ClientSpec(kind="call", module="frontend/lib/own.js", export=export, url_arg=0)
    use = 'const c = require("../lib/own.js");\nexport const f = () => c.requestJson("/api/x");\n'
    tree = {
        "lib/request-json.js": ALIAS_REQUEST_JSON,
        "lib/own.js": "module.exports = { requestJson: (u) => fetch(u), other: (u) => fetch(u) };\n",
        "app/use.js": use,
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(*ALIAS_CLIENTS, spec)))
    assert _rows_and_reported_lines(scan) == reported


def test_a_write_to_a_property_of_the_client_leaves_the_row(scan_tree: Callable[..., Scan]) -> None:
    use = (
        'const c = require("../lib/api.js");\nc.requestJson.displayName = "x";\n'
        'export const f = () => c.requestJson("/api/x");\n'
    )
    scan = _member_scan(scan_tree, use)
    assert _outcomes(scan, "app/use.js", 3) == (["/api/x"], 0)


@pytest.mark.parametrize(
    ("reexport", "use"),
    [
        (
            'import h from "@holder";\nexport default h;\n',
            'import q from "../lib/re.js";\nexport const f = () => register(q);\n',
        ),
        (
            'import h from "@holder";\nexport { h as default };\n',
            'import q from "../lib/re.js";\nexport const f = () => register(q);\n',
        ),
        (
            'import h from "@holder";\nexport { h as k };\n',
            'import { k } from "../lib/re.js";\nexport const f = () => register(k);\n',
        ),
    ],
)
def test_an_aliased_default_imported_and_exported_again_is_followed(
    scan_tree: Callable[..., Scan], reexport: str, use: str
) -> None:
    tree = {
        **DEFAULT_LIB,
        "tsconfig.json": ALIASED_TSCONFIG,
        "lib/hold.js": 'const local = await import("./rj.js");\nexport default local;\n',
        "lib/re.js": reexport,
        "app/use.js": use,
    }
    scan = scan_tree(tree, replace(FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2)[1] == 1


def test_a_declared_package_name_shared_with_a_base_url_file_is_still_resolved(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        **DEFAULT_LIB,
        "package.json": '{"dependencies": {"hold": "1.0.0"}}',
        "tsconfig.json": json.dumps(
            {
                "compilerOptions": {
                    "module": "esnext",
                    "moduleResolution": "bundler",
                    "allowJs": True,
                    "baseUrl": "./lib",
                }
            }
        ),
        "lib/hold.js": 'const local = await import("./rj.js");\nexport default local;\n',
        "app/use.js": 'import h from "hold";\nexport const f = () => register(h);\n',
    }
    scan = scan_tree(tree, replace(FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2)[1] == 1


def test_a_const_copy_of_a_namespace_is_read_once(scan_tree: Callable[..., Scan]) -> None:
    use = 'import * as d from "../lib/rj.js";\nconst n = d;\nexport const f = () => n.default("/api/x");\n'
    scan = _default_scan(scan_tree, use)
    assert _outcomes(scan, "app/use.js", 3) == (["/api/x"], 0)
    assert _outcomes(scan, "app/use.js", 2)[1] == 0


def test_a_rewritten_then_parameter_gives_no_row(scan_tree: Callable[..., Scan]) -> None:
    use = (
        'export const f = () => import("../lib/rj.js").then((m) => {\n  m = other;\n'
        '  return m.default("/api/x");\n});\n'
    )
    scan = _default_scan(scan_tree, use)
    assert all(scan.at("app/use.js", n) == [] for n in (1, 2, 3, 4))
    assert _outcomes(scan, "app/use.js", 3)[1] >= 1


def test_a_module_holder_declared_again_gives_no_row(scan_tree: Callable[..., Scan]) -> None:
    use = 'var m = require("../lib/rj.js");\nfunction m() {}\nexport const f = () => m.default("/api/x");\n'
    scan = _default_scan(scan_tree, use)
    assert all(scan.at("app/use.js", n) == [] for n in (1, 2, 3))
    assert _outcomes(scan, "app/use.js", 3)[1] >= 1


def test_a_namespace_exported_under_another_name_is_no_escape(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        **DEFAULT_LIB,
        "lib/named.js": 'import * as rjns from "./rj.js";\nexport { rjns as y };\n',
        "app/use.js": 'import * as i from "../lib/named.js";\nexport const f = () => i.y.default("/api/x");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2) == (["/api/x"], 0)
    assert [p for p in scan.problems if p.file == "frontend/lib/named.js"] == []


@pytest.mark.parametrize(
    "use",
    [
        (
            'let { requestJson } = await import("../lib/request-json.js");\n'
            '({ requestJson } = { requestJson: (u) => u });\nexport const f = () => requestJson("/api/x");\n'
        ),
        (
            'let { requestJson } = require("../lib/request-json.js");\n[requestJson] = [(u) => u];\n'
            'export const f = () => requestJson("/api/x");\n'
        ),
        (
            'var { requestJson } = require("../lib/request-json.js");\nvar requestJson = (u) => u;\n'
            'export const f = () => requestJson("/api/x");\n'
        ),
    ],
)
def test_a_let_or_var_binding_that_is_assigned_or_declared_again_is_a_diagnostic(
    scan_tree: Callable[..., Scan], use: str
) -> None:
    scan = _default_scan(scan_tree, use)
    assert _outcomes(scan, "app/use.js", 3) == ([], 1)


def test_a_namespace_re_exported_by_name_is_read_through_its_export(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        **DEFAULT_LIB,
        "lib/named.js": 'import * as rjns from "./rj.js";\nexport { rjns };\n',
        "app/use.js": 'import * as i from "../lib/named.js";\nexport const f = () => i.rjns.default("/api/x");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2) == (["/api/x"], 0)


def test_an_unassigned_var_holder_of_a_module_is_a_row_and_no_second_diagnostic(scan_tree: Callable[..., Scan]) -> None:
    use = 'var d = require("../lib/rj.js");\nexport const f = () => d.default("/api/x");\n'
    scan = _default_scan(scan_tree, use)
    assert _outcomes(scan, "app/use.js", 2) == (["/api/x"], 0)


def test_an_unassigned_let_holder_of_an_awaited_import_is_a_row(scan_tree: Callable[..., Scan]) -> None:
    use = 'let m = await import("../lib/rj.js");\nexport const f = () => m.default("/api/x");\n'
    scan = _default_scan(scan_tree, use)
    assert _outcomes(scan, "app/use.js", 2) == (["/api/x"], 0)


def test_a_namespace_export_of_a_module_whose_default_is_a_client_is_a_row(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        **DEFAULT_LIB,
        "app/use.js": 'import * as i from "../lib/index.js";\nexport const f = () => i.rjns.default("/api/x");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert _outcomes(scan, "app/use.js", 2) == (["/api/x"], 0)


@pytest.mark.parametrize(
    "use",
    [
        (
            'let { requestJson } = await import("../lib/request-json.js");\n'
            'export const f = () => requestJson("/api/x");\n'
        ),
        'var { requestJson: j } = require("../lib/request-json.js");\nexport const f = () => j("/api/x");\n',
    ],
)
def test_a_let_binding_nothing_assigns_is_a_row(scan_tree: Callable[..., Scan], use: str) -> None:
    scan = _default_scan(scan_tree, use)
    assert _outcomes(scan, "app/use.js", 2) == (["/api/x"], 0)


def test_a_module_exports_assigned_to_a_name_proves_no_property(scan_tree: Callable[..., Scan]) -> None:
    exports = "const m = module.exports = { json: requestJson };\nm.json = (u) => u;\n"
    api = 'const { requestJson } = require("./request-json.js");\n' + exports
    tree = {
        "lib/request-json.js": ALIAS_REQUEST_JSON,
        "lib/api.js": api,
        "app/use.js": 'const c = require("../lib/api.js");\nexport const f = () => c.json("/api/x");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=ALIAS_CLIENTS))
    assert scan.paths("app/use.js", 2) == []


def test_a_longhand_module_exports_property_is_one_row(scan_tree: Callable[..., Scan]) -> None:
    scan = _apijson_scan(scan_tree, "module.exports = { apiJson: apiJson };\n")
    diagnostics = [p for p in scan.problems if (p.file, p.line) == ("frontend/app/use.js", 2)]
    assert len(scan.at("app/use.js", 2)) + len(diagnostics) == 1
    assert scan.paths("app/use.js", 2) == ["/api/items"]


def test_a_module_exports_assigned_again_proves_no_property(scan_tree: Callable[..., Scan]) -> None:
    exports = "module.exports = { apiJson };\nmodule.exports = { apiJson: (url) => fetch('/other') };\n"
    scan = _apijson_scan(scan_tree, exports)
    assert scan.at("app/use.js", 2) == []
    assert not_resolved(scan) == [("frontend/app/use.js", 2)]


@pytest.mark.parametrize(
    "later",
    [
        "Object.assign(module.exports, { apiJson: (url) => fetch('/other') });",
        "Object.defineProperty(module.exports, 'apiJson', { value: (url) => fetch('/other') });",
        "module.exports.apiJson = (url) => fetch('/other');",
        "module.exports['apiJson'] = (url) => fetch('/other');",
        "exports.apiJson = (url) => fetch('/other');",
    ],
)
def test_any_other_use_of_module_exports_proves_no_property(scan_tree: Callable[..., Scan], later: str) -> None:
    scan = _apijson_scan(scan_tree, f"module.exports = {{ apiJson }};\n{later}\n")
    assert scan.at("app/use.js", 2) == []
    assert [(f, n) for f, n in not_resolved(scan) if f == "frontend/app/use.js"] == [("frontend/app/use.js", 2)]


def test_a_module_exports_shorthand_is_not_an_uncalled_reference(scan_tree: Callable[..., Scan]) -> None:
    for exports in ("module.exports = { apiJson };\n", "module.exports = { apiJson: apiJson };\n"):
        scan = _apijson_scan(scan_tree, exports)
        assert [p for p in scan.problems if p.file == "frontend/lib/api.js"] == []


def test_a_shorthand_property_of_a_reassigned_object_proves_no_client(scan_tree: Callable[..., Scan]) -> None:
    clients = (FETCH_SPEC, ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0))
    api = "export function apiFetch(url: string) {\n  return fetch(url);\n}\n"
    use = (
        'import { apiFetch } from "../lib/api";\n'
        "let p = { apiFetch };\n"
        'p = { apiFetch: (u: string) => fetch("/other") };\n'
        'export const load = () => p.apiFetch("/p");\n'
    )
    scan = scan_tree(
        {"tsconfig.json": TSCONFIG, "lib/api.ts": api, "app/use.ts": use}, replace(FRONTEND, clients=clients)
    )
    assert [c for c in scan.at("app/use.ts", 4) if c["client"] == "apiFetch"] == []


JS_ITEMS_SPEC = replace(ITEMS_SPEC, module="frontend/lib/items.js")
JS_ITEMS_FRONTEND = replace(JS_FRONTEND, clients=(JS_ITEMS_SPEC,))
JS_ITEMS = """\
export class ItemsClient {
  async listItems() {
    return this.request("/projects/p/items");
  }
  async request(url, init) {
    return fetch(url, init);
  }
}
export const shared = new ItemsClient();
"""
JS_DEFAULT = 'import { ItemsClient } from "./items";\nexport default new ItemsClient();\n'


def js_items_tree(items: str = JS_ITEMS, **files: str) -> dict[str, str]:
    return {"lib/items.js": items, **files}


def test_a_method_client_in_javascript_counts_through_this_or_a_const_made_by_new(
    scan_tree: Callable[..., Scan],
) -> None:
    use = (
        'import { ItemsClient, shared } from "../lib/items";\n'
        'import api from "../lib/default";\n'
        "export function own() {\n"
        "  const c = new ItemsClient();\n"
        '  return c.request("/own");\n}\n'
        'export const viaShared = () => shared.request("/shared");\n'
        'export const viaDefault = () => api.request("/default");\n'
    )
    scan = scan_tree(js_items_tree(**{"lib/default.js": JS_DEFAULT, "app/use.js": use}), JS_ITEMS_FRONTEND)
    assert scan.paths("lib/items.js", 3) == ["/projects/p/items"]
    assert scan.paths("app/use.js", 5) == ["/own"]
    assert scan.paths("app/use.js", 7) == ["/shared"]
    assert scan.paths("app/use.js", 8) == ["/default"]
    assert not_resolved(scan) == []


_ESM_API = "export class Api {\n  get(url) { return fetch(url); }\n}\nexport class Other {\n  get(url) {}\n}\n"
_CJS_API = (
    "class Api {\n  get(url) { return fetch(url); }\n}\nclass Other {\n  get(url) {}\n}\n"
    "module.exports = { Api, Other };\n"
)
_ESM_CLASS = "class Api {\n  get(url) { return fetch(url); }\n}\n"
# How a JavaScript file writes the receiver of a method client's member: its lines after the import, and whether
# that proves the receiver with no type read.
_NEW_RECEIVERS = {
    "new": ("new Api().get('/a');", True),
    "new-in-parens": ("(new Api()).get('/a');", True),
    "new-without-parens": ("(new Api).get('/a');", True),
    "new-with-arguments": ("new Api('/x').get('/a');", True),
    "element": ("new Api()['get']('/a');", True),
    "optional": ("new Api()?.get('/a');", True),
    "const": ("const c = new Api();\nc.get('/a');", True),
    "let": ("let c = new Api();\nc.get('/a');", False),
    "a-choice-of-instances": ("(globalThis.x ? new Api() : new Other()).get('/a');", False),
    "a-choice-of-classes": ("new (globalThis.x ? Api : Other)().get('/a');", False),
}
JS_RECEIVERS = {
    **{
        f"{ext}-{name}": (ext, _ESM_API, f"import {{ Api, Other }} from '../lib/api.{ext}';\n{use}", proven)
        for ext in ("js", "mjs", "jsx")
        for name, (use, proven) in _NEW_RECEIVERS.items()
    },
    "imported-under-another-name": (
        "js",
        _ESM_API,
        "import { Api as K } from '../lib/api.js';\nnew K().get('/a');",
        True,
    ),
    "namespace": ("js", _ESM_API, "import * as lib from '../lib/api.js';\nnew lib.Api().get('/a');", True),
    "namespace-const": (
        "js",
        _ESM_API,
        "import * as lib from '../lib/api.js';\nconst c = new lib.Api();\nc.get('/a');",
        True,
    ),
    "required-destructured": ("js", _CJS_API, "const { Api } = require('../lib/api');\nnew Api().get('/a');", True),
    "required-member": ("js", _CJS_API, "const Api = require('../lib/api').Api;\nnew Api().get('/a');", True),
    "required-namespace": ("js", _CJS_API, "const lib = require('../lib/api');\nnew lib.Api().get('/a');", True),
    "required-inline": ("js", _CJS_API, "new (require('../lib/api').Api)().get('/a');", True),
    **{
        f"required-{name}": ("js", _ESM_CLASS + exports, f"{load}\nnew Api().get('/a');", True)
        for name, exports, load in (
            ("under-a-key", "module.exports = { Api: Api };\n", "const { Api } = require('../lib/api');"),
            ("from-exports", "exports.Api = Api;\n", "const { Api } = require('../lib/api');"),
            ("whole", "module.exports = Api;\n", "const Api = require('../lib/api');"),
        )
    },
    "a-rewritten-export": (
        "js",
        _CJS_API + "module.exports.Api = Other;\n",
        "const { Api } = require('../lib/api');\nnew Api().get('/a');",
        False,
    ),
    "a-rewritten-export-elsewhere": (
        "js",
        _CJS_API,
        (
            "const lib = require('../lib/api');\nlib.Api = lib.Other;\nconst { Api } = require('../lib/api');\n"
            "new Api().get('/a');"
        ),
        False,
    ),
    "a-rewritten-class-member": (
        "js",
        _CJS_API,
        "const lib = require('../lib/api');\nlib.Api = lib.Other;\nnew lib.Api().get('/a');",
        False,
    ),
    "a-member-of-an-unknown-object": ("js", _ESM_API, "export const f = (lib) => new lib.Api().get('/a');", False),
    "a-copy-of-the-class": (
        "js",
        _ESM_API,
        "import { Api } from '../lib/api.js';\nconst K = Api;\nnew K().get('/a');",
        False,
    ),
}


@pytest.mark.parametrize(("ext", "api", "use", "proven"), JS_RECEIVERS.values(), ids=JS_RECEIVERS)
def test_a_new_instance_in_javascript_is_a_method_clients_receiver(
    scan_tree: Callable[..., Scan], ext: str, api: str, use: str, proven: bool
) -> None:
    client = _shape_client("method", f"lib/api.{ext}", "Api", member="get", url_arg=0, base_path="")
    scan = scan_tree(
        {f"lib/api.{ext}": api, f"app/use.{ext}": f"{use}\n"}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client))
    )
    rows = [render(u) for c in scan.calls if c["client"] == "Api.get" for u in c["urls"]]
    assert rows == (["/a"] if proven else [])
    line = use.count("\n") + 1
    assert not_resolved(scan) == ([] if proven else [(f"frontend/app/use.{ext}", line)])


def test_javascript_types_prove_no_receiver_of_a_method_client(scan_tree: Callable[..., Scan]) -> None:
    use = (
        'import { ItemsClient } from "../lib/items";\n'
        'export const bare = (x) => x.request("/bare");\n'
        "/** @param {ItemsClient} c */\n"
        'export const typed = (c) => c.request("/typed");\n'
        "export class Holder {\n"
        "  constructor(api) {\n"
        "    /** @type {ItemsClient} */\n"
        "    this.api = api;\n  }\n"
        "  load() {\n"
        '    return this.api.request("/held");\n  }\n}\n'
        "/** @typedef {{ api: ItemsClient }} Deps */\n"
        "/** @param {Deps} deps */\n"
        'export const viaDeps = (deps) => deps.api.request("/deps");\n'
    )
    scan = scan_tree(js_items_tree(**{"app/use.js": use}), JS_ITEMS_FRONTEND)
    assert not_resolved(scan) == [("frontend/app/use.js", n) for n in (2, 4, 11, 16)]
    assert [c["file"] for c in scan.calls] == ["frontend/lib/items.js"]


def test_a_type_only_jsdoc_in_a_javascript_declaration_gives_proves_no_receiver_to_typescript(
    scan_tree: Callable[..., Scan],
) -> None:
    made = (
        'import { ItemsClient } from "./items";\n'
        "/** @returns {ItemsClient} */\n"
        "export function make() {\n  return { request: (url) => fetch(url) };\n}\n"
        "/** @type {ItemsClient} */\n"
        "export const typed = { request: (url) => fetch(url) };\n"
        "export const plain = new ItemsClient();\n"
        "export function cast(o) {\n  return /** @type {ItemsClient} */ (o);\n}\n"
        "export function build() {\n  return new ItemsClient();\n}\n"
    )
    use = (
        'import { make, typed, plain, cast, build } from "../lib/made";\n'
        'export const a = () => make().request("/a");\n'
        'export const b = () => typed.request("/b");\n'
        "export const c = () => {\n  const held = make();\n"
        '  return held.request("/c");\n};\n'
        'export const d = () => plain.request("/d");\n'
        'export const e = () => cast(plain).request("/e");\n'
        'export const f = () => build().request("/f");\n'
    )
    scan = scan_tree(js_items_tree(**{"lib/made.js": made, "app/use.ts": use}), JS_ITEMS_FRONTEND)
    assert not_resolved(scan) == [("frontend/app/use.ts", n) for n in (2, 3, 6, 9)]
    assert scan.paths("app/use.ts", 8) == ["/d"]
    assert scan.paths("app/use.ts", 10) == ["/f"]


def test_a_function_returning_new_proves_a_receiver_only_for_a_class_it_names(scan_tree: Callable[..., Scan]) -> None:
    made = (
        'import { ItemsClient } from "./items";\n'
        "class Other {\n  request(url) {}\n}\n"
        "export function reassigned() {\n  let K = ItemsClient;\n  K = Other;\n  return new K();\n}\n"
        "/** @type {typeof ItemsClient} */\nconst Typed = Other;\n"
        "export function typed() {\n  return new Typed();\n}\n"
        "export function chosen(c) {\n  return new (c ? ItemsClient : Other)();\n}\n"
        "export const arrow = () => new ItemsClient();\n"
        "export async function later() {\n  return new ItemsClient();\n}\n"
    )
    names = ("reassigned", "typed", "chosen", "arrow", "later")
    use = f'import {{ {", ".join(names)} }} from "../lib/made";\n' + "".join(
        f'export const use_{n} = () => {n}().request("/{n}");\n' for n in names
    )
    scan = scan_tree(js_items_tree(**{"lib/made.js": made, "app/use.ts": use}), JS_ITEMS_FRONTEND)
    assert scan.paths("app/use.ts", 5) == ["/arrow"]
    assert [n for f, n in not_resolved(scan) if f == "frontend/app/use.ts"] == [2, 3, 4, 6]


OTHER_TS = ITEMS_TS.replace("ItemsClient", "Other")


def test_a_receiver_that_may_be_another_class_is_no_client_call(scan_tree: Callable[..., Scan]) -> None:
    use = (
        'import { ItemsClient } from "../lib/items";\nimport { Other } from "../lib/other";\n'
        'export const union = (c: boolean) => new (c ? ItemsClient : Other)().request("/union");\n'
        'export const typed = (r: ItemsClient | Other) => r.request("/typed");\n'
        'export const maybe = (r?: ItemsClient | null) => r?.request("/maybe");\n'
        'export const only = (r: ItemsClient) => r.request("/only");\n'
    )
    scan = scan_tree(items_tree(**{"lib/other.ts": OTHER_TS, "app/uses.ts": use}), ITEMS_FRONTEND)
    assert [n for f, n in not_resolved(scan) if f == "frontend/app/uses.ts"] == [3, 4]
    assert scan.paths("app/uses.ts", 5) == ["/maybe"]
    assert scan.paths("app/uses.ts", 6) == ["/only"]


def test_a_javascript_receiver_that_may_be_another_class_is_no_client_call(scan_tree: Callable[..., Scan]) -> None:
    other = "export class Other {\n  request(url) {\n    return fetch(url);\n  }\n}\n"
    use = (
        'import { ItemsClient } from "../lib/items";\nimport { Other } from "../lib/other";\n'
        "export function pick(cond) {\n  const mixed = cond ? new ItemsClient() : new Other();\n"
        '  return mixed.request("/mixed");\n}\n'
        'export function own() {\n  const c = new ItemsClient();\n  return c.request("/own");\n}\n'
    )
    scan = scan_tree(js_items_tree(**{"lib/other.js": other, "app/use.js": use}), JS_ITEMS_FRONTEND)
    assert [n for f, n in not_resolved(scan) if f == "frontend/app/use.js"] == [5]
    assert scan.paths("app/use.js", 9) == ["/own"]


def test_a_prototype_assignment_in_javascript_is_a_reference_to_the_client(scan_tree: Callable[..., Scan]) -> None:
    use = 'import { ItemsClient } from "../lib/items";\nItemsClient.prototype.request = function (url) {};\n'
    scan = scan_tree(js_items_tree(**{"app/patch.js": use}), JS_ITEMS_FRONTEND)
    assert [p.file for p in unparsed(scan, "client_reference_not_called")] == ["frontend/app/patch.js"]


def test_a_jsdoc_private_member_is_public(scan_tree: Callable[..., Scan]) -> None:
    private = JS_ITEMS.replace("  async request(", "  /** @private */\n  async request(")
    use = 'export const probe = (x) => x.request("/x");\n'
    scan = scan_tree(js_items_tree(private, **{"app/use.js": use}), JS_ITEMS_FRONTEND)
    assert not_resolved(scan) == [("frontend/app/use.js", 1)]


def test_a_jsdoc_readonly_field_is_no_proof(scan_tree: Callable[..., Scan]) -> None:
    fields = """\
export class ItemsClient {
  /** @readonly */
  itemsUrl;
  constructor(projectId) {
    this.itemsUrl = `/projects/${projectId}/items`;
  }
  async getItem(id) {
    return this.request(`${this.itemsUrl}/${id}`);
  }
  async request(url, init) {
    return fetch(url, init);
  }
}
"""
    hashed = fields.replace("/** @readonly */\n  itemsUrl;", "#itemsUrl;").replace("this.itemsUrl", "this.#itemsUrl")
    control = scan_tree(js_items_tree(hashed), JS_ITEMS_FRONTEND)
    assert [c["function"] for c in control.calls] == ["getItem"]
    assert not_static(control) == []
    scan = scan_tree(js_items_tree(fields), JS_ITEMS_FRONTEND)
    assert scan.calls == []
    assert not_static(scan) == [8]


def test_a_private_typescript_member_called_from_javascript_is_not_resolved(scan_tree: Callable[..., Scan]) -> None:
    items = ITEMS_TS.replace(*PRIVATE_REQUEST)
    use = 'export const probe = (x) => x.request("/x");\n'
    scan = scan_tree({"lib/items.ts": items, "app/use.js": use}, replace(JS_FRONTEND, clients=(ITEMS_SPEC,)))
    assert not_resolved(scan) == [("frontend/app/use.js", 1)]


FIELDS_TS = """\
class Base {}
declare function register(x: unknown): void;
export class ItemsClient {
  private readonly itemsUrl: string;
  private readonly root = "/api";
  private readonly listUrl = "/projects/all";
  private alias = "";
  constructor(options: { projectId: string }) {
    this.itemsUrl = `/projects/${encodeURIComponent(options.projectId)}/items`;
  }
  get ready() {
    return this.request(`${this.itemsUrl}/ready`);
  }
  async load(): Promise<unknown> {
    return 1;
  }
  async getItem(id: string) {
    return this.request(`${this.itemsUrl}/${encodeURIComponent(id)}`);
  }
  async listAll() {
    return this.request(this.listUrl);
  }
  private async request(url: string, init?: RequestInit) {
    return fetch(url, init);
  }
}
"""
FIELDS_CTOR = "  constructor(options: { projectId: string }) {"
FIELDS_WRITE = "    this.itemsUrl = `/projects/${encodeURIComponent(options.projectId)}/items`;"
FIELDS_LOAD = "  async load(): Promise<unknown> {"
FIELDS_GET_ITEM = "    return this.request(`${this.itemsUrl}/${encodeURIComponent(id)}`);"
FIELDS_LIST_ALL = "    return this.request(this.listUrl);"
FIELDS_URL = "/projects/{param:encodeURIComponent(options.projectId)}/items/{param:encodeURIComponent(id)}"


def field_rows(scan: Scan) -> dict[str, list[str]]:
    return {c["function"]: [render(u) for u in c["urls"]] for c in scan.calls}


def not_static(scan: Scan) -> list[int | None]:
    return [p.line for p in scan.kinds("unresolved_frontend_path") if "(url_not_static)" in p.message]


def edit(source: str, *changes: tuple[str, str]) -> str:
    for old, new in changes:
        assert source.count(old) >= 1, old
        source = source.replace(old, new)
    return source


def assert_field_refused(
    scan_tree: Callable[..., Scan], *changes: tuple[str, str], function: str = "getItem", **files: str
) -> None:
    control = scan_tree(items_tree(FIELDS_TS), ITEMS_FRONTEND)
    source = edit(FIELDS_TS, *changes)
    changed = scan_tree(items_tree(source, **files), ITEMS_FRONTEND)
    call = FIELDS_GET_ITEM if function == "getItem" else FIELDS_LIST_ALL
    line = source.splitlines().index(call) + 1
    assert function in field_rows(control)
    assert line not in not_static(control)
    assert function not in field_rows(changed)
    assert line in not_static(changed)


def assert_field_kept(
    scan_tree: Callable[..., Scan], *changes: tuple[str, str], function: str = "getItem", **files: str
) -> Scan:
    scan = scan_tree(items_tree(edit(FIELDS_TS, *changes), **files), ITEMS_FRONTEND)
    assert function in field_rows(scan)
    assert not_static(scan) == []
    return scan


def test_a_field_set_once_in_the_constructor_gives_the_path_of_a_method_that_reads_it(
    scan_tree: Callable[..., Scan],
) -> None:
    scan = scan_tree(items_tree(FIELDS_TS), ITEMS_FRONTEND)
    assert field_rows(scan) == {
        "ready": ["/projects/{param:encodeURIComponent(options.projectId)}/items/ready"],
        "getItem": [FIELDS_URL],
        "listAll": ["/projects/all"],
    }
    assert not_static(scan) == []


def test_a_hash_private_field_and_a_readonly_initializer_field_are_read_too(scan_tree: Callable[..., Scan]) -> None:
    hashed = edit(
        FIELDS_TS, ("private readonly itemsUrl: string;", "#itemsUrl: string;"), ("this.itemsUrl", "this.#itemsUrl")
    )
    scan = scan_tree(items_tree(hashed), ITEMS_FRONTEND)
    assert field_rows(scan)["getItem"] == [FIELDS_URL]
    plain = edit(
        FIELDS_TS, ("readonly itemsUrl: string;", 'readonly itemsUrl = "/projects/p/items";'), (FIELDS_WRITE, "")
    )
    assert field_rows(scan_tree(items_tree(plain), ITEMS_FRONTEND))["getItem"] == [
        "/projects/p/items/{param:encodeURIComponent(id)}"
    ]


@pytest.mark.parametrize(
    "write", ['other.#itemsUrl = "/legacy/items";', '[other.#itemsUrl] = ["/legacy/items"];', "other.#itemsUrl++;"]
)
def test_a_hash_private_field_written_through_another_instance_is_not_read(
    scan_tree: Callable[..., Scan], write: str
) -> None:
    hashed = (
        ("private readonly itemsUrl: string;", "#itemsUrl: string;"),
        ("this.itemsUrl", "this.#itemsUrl"),
    )
    retarget = (FIELDS_LOAD, f"  retarget(other: ItemsClient) {{ {write} }}\n" + FIELDS_LOAD)
    control = scan_tree(items_tree(edit(FIELDS_TS, *hashed)), ITEMS_FRONTEND)
    source = edit(FIELDS_TS, *hashed, retarget)
    changed = scan_tree(items_tree(source), ITEMS_FRONTEND)
    line = source.splitlines().index(FIELDS_GET_ITEM.replace("this.itemsUrl", "this.#itemsUrl")) + 1
    assert "getItem" in field_rows(control)
    assert not_static(control) == []
    assert "getItem" not in field_rows(changed)
    assert line in not_static(changed)


def test_a_field_that_is_neither_readonly_nor_hash_private_is_not_read(scan_tree: Callable[..., Scan]) -> None:
    assert_field_refused(scan_tree, ("private readonly itemsUrl: string;", "private itemsUrl: string;"))


def test_a_second_constructor_write_refuses_the_field(scan_tree: Callable[..., Scan]) -> None:
    assert_field_refused(scan_tree, (FIELDS_WRITE, FIELDS_WRITE + ' this.itemsUrl = "/other";'))


def test_a_readonly_field_assigned_in_a_method_is_not_read(scan_tree: Callable[..., Scan]) -> None:
    assert_field_refused(scan_tree, (FIELDS_LOAD, '  async load(): Promise<unknown> { this.itemsUrl = "/x";'))


def test_a_field_written_in_a_method_and_not_the_constructor_is_not_read(scan_tree: Callable[..., Scan]) -> None:
    assert_field_refused(
        scan_tree, (FIELDS_WRITE, ""), (FIELDS_LOAD, '  async load(): Promise<unknown> { this.itemsUrl = "/x";')
    )


@pytest.mark.parametrize(
    "write",
    [
        'this.itemsUrl += "/x";',
        "[this.itemsUrl] = [`/x`];",
        '({ a: this.itemsUrl } = { a: "/x" });',
        "delete this.itemsUrl;",
        "this.itemsUrl++;",
    ],
)
def test_every_form_of_write_counts(scan_tree: Callable[..., Scan], write: str) -> None:
    assert_field_refused(scan_tree, (FIELDS_LOAD, f"  async load(): Promise<unknown> {{ {write}"))


def test_a_parameter_property_is_not_read(scan_tree: Callable[..., Scan]) -> None:
    assert_field_refused(
        scan_tree,
        ("  private readonly itemsUrl: string;\n", ""),
        (
            FIELDS_CTOR,
            '  constructor(options: { projectId: string }, private readonly itemsUrl = "/projects/p/items") {',
        ),
        (FIELDS_WRITE, ""),
    )


def test_a_declare_field_is_not_read(scan_tree: Callable[..., Scan]) -> None:
    assert_field_refused(
        scan_tree, ("private readonly itemsUrl: string;", "private declare readonly itemsUrl: string;")
    )


def test_a_class_with_an_extends_clause_is_not_read(scan_tree: Callable[..., Scan]) -> None:
    assert_field_refused(scan_tree, ("export class ItemsClient {", "export class ItemsClient extends Base {"))


def test_a_subclass_in_a_non_test_file_refuses_the_client_even_through_an_alias(scan_tree: Callable[..., Scan]) -> None:
    sub = 'import { ItemsClient as Parent } from "./items";\nexport class Sub extends Parent {}\n'
    control = scan_tree(items_tree(FIELDS_TS), ITEMS_FRONTEND)
    changed = scan_tree(items_tree(FIELDS_TS, **{"lib/sub.ts": sub}), ITEMS_FRONTEND)
    assert field_rows(control)
    assert unparsed(control, "client_subclassed") == []
    assert changed.calls == []
    assert [p.file for p in unparsed(changed, "client_subclassed")] == ["frontend/lib/sub.ts"]


@pytest.mark.parametrize(("sub", "lines"), INDIRECT_SUBCLASSES.values(), ids=INDIRECT_SUBCLASSES)
def test_a_subclass_through_a_const_refuses_the_field_client(
    scan_tree: Callable[..., Scan], sub: str, lines: list[int]
) -> None:
    control = scan_tree(items_tree(FIELDS_TS), ITEMS_FRONTEND)
    changed = scan_tree(items_tree(FIELDS_TS, **{"lib/sub.ts": sub.replace("../lib/items", "./items")}), ITEMS_FRONTEND)
    assert field_rows(control)
    assert unparsed(control, "client_subclassed") == []
    assert changed.calls == []
    assert reported(changed) == [("frontend/lib/sub.ts", n) for n in lines]


def test_a_subclass_in_a_test_file_keeps_the_row(scan_tree: Callable[..., Scan]) -> None:
    sub = 'import { ItemsClient } from "./items";\nexport class Double extends ItemsClient {}\n'
    scan = assert_field_kept(scan_tree, **{"lib/items.test.ts": sub})
    assert field_rows(scan)["getItem"] == [FIELDS_URL]


@pytest.mark.parametrize(
    "line",
    [
        '  async load(k = "root"): Promise<unknown> { return (this as any)[k];',
        '  async load(): Promise<unknown> { return new (this.constructor as any)({ projectId: "p" });',
        '  async load(): Promise<unknown> { return Object.assign(this, { itemsUrl: "/x" });',
        "  async load(): Promise<unknown> { register(this);",
        "  async load(): Promise<unknown> { const self = this;",
        "  async load(): Promise<unknown> { return [1].map(() => this)[0];",
    ],
)
def test_a_class_that_lets_this_escape_is_not_read(scan_tree: Callable[..., Scan], line: str) -> None:
    assert_field_refused(scan_tree, (FIELDS_LOAD, line))


def test_a_class_prototype_in_the_program_is_not_read(scan_tree: Callable[..., Scan]) -> None:
    use = 'import { ItemsClient } from "./items";\nexport const proto = ItemsClient.prototype;\n'
    assert_field_refused(scan_tree, **{"lib/proto.ts": use})


@pytest.mark.parametrize(
    "ctor",
    [
        FIELDS_CTOR + " this.load();",
        FIELDS_CTOR + " this.ready;",
        FIELDS_CTOR + " if (!options.projectId) return;",
        "  constructor(options: { projectId: string }, early = this.ready) {",
        FIELDS_CTOR + " this.alias = this.root;",
        FIELDS_CTOR + " this.alias = String(this.load());",
        FIELDS_CTOR + " const before = this.alias;",
    ],
)
def test_a_constructor_that_could_read_the_field_before_it_is_set_refuses_it(
    scan_tree: Callable[..., Scan], ctor: str
) -> None:
    assert_field_refused(scan_tree, (FIELDS_CTOR, ctor))


def test_an_initializer_that_runs_code_before_a_constructor_write_refuses_the_field(
    scan_tree: Callable[..., Scan],
) -> None:
    assert_field_refused(scan_tree, ('private readonly root = "/api";', "private readonly root = this.ready;"))


def test_an_initializer_that_runs_code_before_an_initializer_write_refuses_the_field(
    scan_tree: Callable[..., Scan],
) -> None:
    assert_field_refused(
        scan_tree,
        ('private readonly root = "/api";', "private readonly root = this.load();"),
        function="listAll",
    )


def test_a_field_initializer_reading_another_field_leaves_that_part_a_hole(scan_tree: Callable[..., Scan]) -> None:
    assert_field_refused(
        scan_tree,
        ('private readonly listUrl = "/projects/all";', "private readonly listUrl = `${this.root}/all`;"),
        function="listAll",
    )


def test_a_field_set_from_a_value_that_calls_a_method_is_not_read(scan_tree: Callable[..., Scan]) -> None:
    assert_field_refused(scan_tree, (FIELDS_WRITE, "    this.itemsUrl = String(this.load());"))


def test_writes_to_other_fields_and_calls_after_the_write_keep_the_row(scan_tree: Callable[..., Scan]) -> None:
    assert_field_kept(scan_tree, (FIELDS_CTOR, FIELDS_CTOR + ' this.alias = "x";'))
    assert_field_kept(scan_tree, (FIELDS_WRITE, FIELDS_WRITE + " this.load(); this.alias = this.root;"))
    assert_field_kept(scan_tree, (FIELDS_CTOR, FIELDS_CTOR + " if (!options.projectId) throw new Error('x');"))


FORWARD_TS = """\
export class ItemsClient {
  private readonly itemsUrl = "/projects/p/items";
  async addItem() {
    return this.postForm(this.itemsUrl, {});
  }
  async renameItem(id: string) {
    return this.postForm(`${this.itemsUrl}/${id}/name`, {}, undefined);
  }
  private async postForm(url: string, fields: object, signal?: AbortSignal) {
    return this.request(url, { method: "POST", body: JSON.stringify(fields), ...(signal === undefined ? {} : { signal \
}) });
  }
  async request(url: string, init?: RequestInit) {
    return fetch(url, init);
  }
}
"""
FORWARD_ADD = "    return this.postForm(this.itemsUrl, {});"
FORWARD_INNER = (
    '    return this.request(url, { method: "POST", body: JSON.stringify(fields), ...(signal === undefined ? {} : '
    "{ signal }) });"
)
FORWARD_DECL = "  private async postForm(url: string, fields: object, signal?: AbortSignal) {"
FORWARD_CLASS_END = "  async request(url: string, init?: RequestInit) {"


def forwarded(scan: Scan, callee: str) -> dict[str, tuple[str, list[str]]]:
    return {c["function"]: (c["method"], [render(u) for u in c["urls"]]) for c in scan.calls if c["callee"] == callee}


def assert_forward_refused(scan_tree: Callable[..., Scan], *changes: tuple[str, str], callee: str = "postForm") -> None:
    control = scan_tree(items_tree(FORWARD_TS), ITEMS_FRONTEND)
    source = edit(FORWARD_TS, *changes)
    changed = scan_tree(items_tree(source), ITEMS_FRONTEND)
    line = source.splitlines().index(FORWARD_INNER) + 1
    assert callee in {c["callee"] for c in control.calls}
    assert not_static(control) == []
    assert callee not in {c["callee"] for c in changed.calls}
    assert line in not_static(changed)


def test_a_private_forwarder_is_read_at_each_call_of_it(scan_tree: Callable[..., Scan]) -> None:
    scan = scan_tree(items_tree(FORWARD_TS), ITEMS_FRONTEND)
    assert forwarded(scan, "postForm") == {
        "addItem": ("POST", ["/projects/p/items"]),
        "renameItem": ("POST", ["/projects/p/items/{param:id}/name"]),
    }
    assert not_static(scan) == []
    add = scan.one("lib/items.ts", FORWARD_TS.splitlines().index(FORWARD_ADD) + 1)
    assert (add["kind"], add["client"], add["raw"]) == ("method", "ItemsClient.request", "this.itemsUrl")
    assert scan.kinds("unresolved_http_method") == []


def test_sites_with_different_urls_each_give_a_row(scan_tree: Callable[..., Scan]) -> None:
    scan = scan_tree(items_tree(FORWARD_TS), ITEMS_FRONTEND)
    lines = {c["line"] for c in scan.calls if c["callee"] == "postForm"}
    assert len(lines) == 2


def test_a_private_forwarder_that_is_never_called_gives_no_row(scan_tree: Callable[..., Scan]) -> None:
    source = edit(
        FORWARD_TS,
        (FORWARD_ADD, "    return {};"),
        ("    return this.postForm(`${this.itemsUrl}/${id}/name`, {}, undefined);", "    return {};"),
    )
    scan = scan_tree(items_tree(source), ITEMS_FRONTEND)
    assert scan.calls == []
    assert not_static(scan) == []


def test_a_hash_private_forwarder_is_followed_and_refused_as_a_value(scan_tree: Callable[..., Scan]) -> None:
    hashed = edit(FORWARD_TS, ("this.postForm", "this.#postForm"), ("private async postForm", "async #postForm"))
    scan = scan_tree(items_tree(hashed), ITEMS_FRONTEND)
    assert set(forwarded(scan, "#postForm")) == {"addItem", "renameItem"}
    as_value = edit(hashed, ("    return this.#postForm(this.itemsUrl, {});", "    return [1].map(this.#postForm);"))
    changed = scan_tree(items_tree(as_value), ITEMS_FRONTEND)
    assert set(forwarded(changed, "#postForm")) == set()
    assert as_value.splitlines().index(FORWARD_INNER) + 1 in not_static(changed)


def test_a_forwarder_also_passed_as_a_value_is_not_followed(scan_tree: Callable[..., Scan]) -> None:
    assert_forward_refused(scan_tree, (FORWARD_ADD, "    return [1].map(this.postForm);"))


def test_a_forwarder_called_through_an_untyped_object_is_not_followed(scan_tree: Callable[..., Scan]) -> None:
    assert_forward_refused(
        scan_tree,
        (FORWARD_ADD, "    return other.postForm(this.itemsUrl, {});"),
        ("export class", "declare const other: any;\nexport class"),
        (
            "    return this.postForm(`${this.itemsUrl}/${id}/name`, {}, undefined);",
            "    return other.postForm(id, {});",
        ),
    )


def test_a_forwarder_named_by_a_destructuring_is_not_followed(scan_tree: Callable[..., Scan]) -> None:
    assert_forward_refused(
        scan_tree,
        (FORWARD_ADD, "    const { postForm } = other; return postForm(this.itemsUrl, {});"),
        ("export class", "declare const other: any;\nexport class"),
    )


def test_a_forwarder_that_reassigns_its_url_parameter_is_not_followed(scan_tree: Callable[..., Scan]) -> None:
    assert_forward_refused(scan_tree, (FORWARD_DECL, FORWARD_DECL + ' url = url + "/x";'))


def test_a_recursive_forwarder_is_not_followed(scan_tree: Callable[..., Scan]) -> None:
    assert_forward_refused(scan_tree, (FORWARD_DECL, FORWARD_DECL + " if (!fields) return this.postForm(url, {});"))


def test_a_class_that_lets_this_escape_does_not_have_its_forwarders_followed(scan_tree: Callable[..., Scan]) -> None:
    assert_forward_refused(
        scan_tree,
        (FORWARD_ADD, "    register(this);\n" + FORWARD_ADD),
        (FORWARD_CLASS_END, "  declare register: (x: unknown) => void;\n" + FORWARD_CLASS_END),
    )


def test_a_forwarder_that_is_an_arrow_property_is_not_followed(scan_tree: Callable[..., Scan]) -> None:
    arrow = (
        "  private postForm = async (url: string, fields: object, signal?: AbortSignal) => {\n"
        '    return this.request(url, { method: "POST", body: JSON.stringify(fields), ...(signal === '
        "undefined ? {} : { signal }) });\n"
        "  };\n"
    )
    control = scan_tree(items_tree(FORWARD_TS), ITEMS_FRONTEND)
    changed_source = edit(
        FORWARD_TS,
        (FORWARD_DECL + "\n" + FORWARD_INNER + "\n  }\n", arrow),
    )
    changed = scan_tree(items_tree(changed_source), ITEMS_FRONTEND)
    assert "postForm" in {c["callee"] for c in control.calls}
    assert "postForm" not in {c["callee"] for c in changed.calls}
    assert not_static(changed)


def test_a_public_forwarder_is_not_followed(scan_tree: Callable[..., Scan]) -> None:
    assert_forward_refused(scan_tree, ("  private async postForm", "  async postForm"))


PAGES_TS = """\
export class PagesClient {
  private readonly listUrl = "/projects/p/pages";
  async list(next: string | null, signal?: AbortSignal) {
    return this.getJson(this.listUrl, next, signal === undefined ? {} : { signal });
  }
  private async getJson(path: string, next: string | null, init: RequestInit = {}) {
    return this.send(path, next, init);
  }
  private async send(path: string, next: string | null, init: RequestInit) {
    const page = next === null ? path : `${path}?after=${next}`;
    return this.request(page, init);
  }
  async request(url: string, init?: RequestInit) {
    return fetch(url, init);
  }
}
"""
PAGES_SPEC = ClientSpec(
    kind="method", module="frontend/lib/items.ts", export="PagesClient", member="request", url_arg=0, init_arg=1
)
PAGES_FRONTEND = replace(FRONTEND, clients=(PAGES_SPEC,))
PAGES_SITE = "    return this.getJson(this.listUrl, next, signal === undefined ? {} : { signal });"
PAGES_INNER = "    return this.request(page, init);"


def pages(scan_tree: Callable[..., Scan], *changes: tuple[str, str]) -> Scan:
    return scan_tree(items_tree(edit(PAGES_TS, *changes)), PAGES_FRONTEND)


def test_two_private_levels_are_read_at_the_outermost_call(scan_tree: Callable[..., Scan]) -> None:
    scan = pages(scan_tree)
    [row] = scan.calls
    assert (row["callee"], row["function"], row["method"], row["raw"]) == ("getJson", "list", "GET", "this.listUrl")
    assert row["line"] == PAGES_TS.splitlines().index(PAGES_SITE) + 1
    assert [render(u) for u in row["urls"]] == ["/projects/p/pages", "/projects/p/pages?after={query:next}"]
    assert scan.kinds("unresolved_http_method") == []
    assert not_static(scan) == []


def test_a_conditional_init_whose_branches_agree_gives_that_method(scan_tree: Callable[..., Scan]) -> None:
    both = '{ method: "POST" }'
    [row] = pages(
        scan_tree,
        (
            PAGES_SITE,
            (
                f"    return this.getJson(this.listUrl, next, signal === undefined ? {both} : {{ method: 'post', "
                f"signal }});"
            ),
        ),
    ).calls
    assert row["method"] == "POST"


def test_a_conditional_init_with_different_methods_is_unknown(scan_tree: Callable[..., Scan]) -> None:
    control = pages(scan_tree)
    changed = pages(
        scan_tree,
        (
            PAGES_SITE,
            (
                '    return this.getJson(this.listUrl, next, signal === undefined ? { method: "POST" } : { '
                'method: "PUT" });'
            ),
        ),
    )
    assert [c["method"] for c in control.calls] == ["GET"]
    assert control.kinds("unresolved_http_method") == []
    assert [c["method"] for c in changed.calls] == ["UNKNOWN"]
    [limit] = changed.kinds("unresolved_http_method")
    assert "has several values" in limit.message


def test_a_conditional_init_with_an_unreadable_branch_is_unknown(scan_tree: Callable[..., Scan]) -> None:
    changed = pages(
        scan_tree, (PAGES_SITE, "    return this.getJson(this.listUrl, next, signal === undefined ? {} : signal);")
    )
    assert [c["method"] for c in changed.calls] == ["UNKNOWN"]
    assert len(changed.kinds("unresolved_http_method")) == 1


def test_a_chain_that_calls_back_into_itself_is_not_followed(scan_tree: Callable[..., Scan]) -> None:
    control = pages(scan_tree)
    changed = pages(
        scan_tree,
        (
            "  private async send(path: string, next: string | null, init: RequestInit) {",
            (
                "  private async send(path: string, next: string | null, init: RequestInit) { if (!next) return "
                "this.getJson(path, next, init);"
            ),
        ),
    )
    line = PAGES_TS.splitlines().index(PAGES_INNER) + 1
    assert len(control.calls) == 1
    assert not_static(control) == []
    assert changed.calls == []
    assert line in not_static(changed)


def test_a_chain_through_a_forwarder_used_as_a_value_is_not_followed(scan_tree: Callable[..., Scan]) -> None:
    control = pages(scan_tree)
    changed = pages(scan_tree, (PAGES_SITE + "\n", PAGES_SITE + "\n    [1].map(this.send);\n"))
    line = PAGES_TS.splitlines().index(PAGES_INNER) + 2
    assert len(control.calls) == 1
    assert not_static(control) == []
    assert changed.calls == []
    assert line in not_static(changed)


JSON_TS = """\
export class ReadClient {
  private readonly readUrl = "/projects/p/read";
  async load() {
    return this.json(this.readUrl);
  }
  private async json(path: string) {
    const response = await this.send(path);
    return response.json();
  }
  private async send(path: string): Promise<Response> {
    return this.request(path);
  }
  async request(url: string, init?: RequestInit) {
    return fetch(url, init);
  }
}
"""
JSON_SPEC = ClientSpec(
    kind="method", module="frontend/lib/items.ts", export="ReadClient", member="request", url_arg=0, init_arg=1
)
JSON_FRONTEND = replace(FRONTEND, clients=(JSON_SPEC,))
JSON_LOAD = "    return this.json(this.readUrl);"
JSON_INNER = "    return this.request(path);"


def test_a_member_of_another_type_with_the_forwarders_name_does_not_block_following(
    scan_tree: Callable[..., Scan],
) -> None:
    scan = scan_tree(items_tree(JSON_TS), JSON_FRONTEND)
    [row] = scan.calls
    assert (row["callee"], row["function"], row["method"]) == ("json", "load", "GET")
    assert scan.paths("lib/items.ts", JSON_TS.splitlines().index(JSON_LOAD) + 1) == ["/projects/p/read"]
    assert not_static(scan) == []
    annotated = edit(JSON_TS, ("const response = await", "const response: Response = await"))
    assert len(scan_tree(items_tree(annotated), JSON_FRONTEND).calls) == 1
    through_field = edit(
        JSON_TS,
        (
            "    return response.json();",
            "    const raw = await this.fetchImpl.call(globalThis, path);\n    return [response.json(), raw.json()];",
        ),
        ("  async request(", "  private readonly fetchImpl: typeof fetch = fetch;\n  async request("),
    )
    assert len(scan_tree(items_tree(through_field), JSON_FRONTEND).calls) == 1


def test_an_untyped_reference_to_the_forwarders_name_still_blocks_following(scan_tree: Callable[..., Scan]) -> None:
    control = scan_tree(items_tree(JSON_TS), JSON_FRONTEND)
    changed_source = edit(JSON_TS, (JSON_LOAD, JSON_LOAD + "\n    (this as any).json;"))
    changed = scan_tree(items_tree(changed_source), JSON_FRONTEND)
    line = changed_source.splitlines().index(JSON_INNER) + 1
    assert len(control.calls) == 1
    assert not_static(control) == []
    assert changed.calls == []
    assert line in not_static(changed)


PEER = '  async peer(other: {type}) {\n    return {receiver}.json("/projects/p/other");\n  }\n  async request('


def peer_source(type_: str, receiver: str = "other") -> str:
    return edit(JSON_TS, ("  async request(", PEER.replace("{type}", type_).replace("{receiver}", receiver)))


@pytest.mark.parametrize(
    ("type_", "receiver", "header"),
    [
        ("NonNullable<ReadClient>", "other", ""),
        ("InstanceType<typeof ReadClient>", "other", ""),
        ("Peer", "other", 'import type { Peer } from "./missing-peer";\n'),
        ("Response", "sharedClient", ""),
    ],
)
def test_a_receiver_that_is_not_a_platform_value_blocks_following(
    scan_tree: Callable[..., Scan], type_: str, receiver: str, header: str
) -> None:
    control_source = peer_source("Response")
    changed_source = header + peer_source(type_, receiver)
    if receiver != "other":
        changed_source = changed_source.replace("other: Response", "")
    control = scan_tree(items_tree(control_source), JSON_FRONTEND)
    changed = scan_tree(items_tree(changed_source), JSON_FRONTEND)
    line = changed_source.splitlines().index("    const response = await this.send(path);") + 1
    assert len(control.calls) == 1
    assert not_static(control) == []
    assert changed.calls == []
    assert line in not_static(changed)


GLOBAL_TS = """\
export class Loader {
  async load(id: string) {
    return this.get(`/api/items/${id}`);
  }
  private get(url: string) {
    return fetch(url);
  }
}
"""
FETCH_FRONTEND = replace(FRONTEND, clients=(FETCH_SPEC,))


def test_a_global_client_inside_a_private_method_is_read_at_its_calls(scan_tree: Callable[..., Scan]) -> None:
    scan = scan_tree({"tsconfig.json": TSCONFIG, "lib/loader.ts": GLOBAL_TS}, FETCH_FRONTEND)
    [row] = scan.calls
    assert (row["kind"], row["callee"], row["function"], row["line"]) == ("global", "get", "load", 3)
    assert scan.paths("lib/loader.ts", 3) == ["/api/items/{param:id}"]
    assert not_static(scan) == []
    public = edit(GLOBAL_TS, ("private get", "get"))
    changed = scan_tree({"tsconfig.json": TSCONFIG, "lib/loader.ts": public}, FETCH_FRONTEND)
    assert changed.calls == []
    assert not_static(changed) == [6]
    static = edit(GLOBAL_TS, ("private get", "private static get"), ("this.get(", "Loader.get("))
    changed = scan_tree({"tsconfig.json": TSCONFIG, "lib/loader.ts": static}, FETCH_FRONTEND)
    assert changed.calls == []
    assert not_static(changed) == [6]


# Writes on `opts` that may set or remove its `method`.
METHOD_WRITES = {
    "assigned": 'opts.method = "POST";',
    "compound": 'opts.method ||= "POST";',
    "added-to": 'opts.method += "X";',
    "updated": "opts.method++;",
    "element": 'opts["method"] = "POST";',
    "template-element": 'opts[`method`] = "POST";',
    "constant-key": 'const K = "method";\nopts[K] = "POST";',
    "unreadable-key": 'opts[window.key] = "POST";',
    "array-target": '[opts.method] = ["POST"];',
    "object-target": '({ verb: opts.method } = { verb: "POST" });',
    "for-of-target": 'for (opts.method of ["POST"]);',
    "for-in-target": "for (opts.method in window.verbs);",
    "parenthesized": '(opts).method = "POST";',
    "in-a-function": 'export const post = () => { opts.method = "POST"; };',
    "assign": 'Object.assign(opts, { method: "POST" });',
    "assign-later-source": 'Object.assign(opts, { headers: {} }, { method: "POST" });',
    "assign-unreadable": "Object.assign(opts, window.extra);",
    "assign-const": 'const more = { method: "POST" };\nObject.assign(opts, more);',
    "assign-written-const": 'const more = {};\nmore.method = "POST";\nObject.assign(opts, more);',
    "define-property": 'Object.defineProperty(opts, "method", { value: "POST" });',
    "define-property-unreadable": 'Object.defineProperty(opts, window.key, { value: "POST" });',
    "define-properties": 'Object.defineProperties(opts, { method: { value: "POST" } });',
    "reflect-set": 'Reflect.set(opts, "method", "POST");',
    "assign-parenthesized": '(Object).assign(opts, { method: "POST" });',
    "assign-bracketed": 'Object["assign"](opts, { method: "POST" });',
    "through-an-alias": 'const other = opts;\nother.method = "POST";',
    "through-a-literal": 'const all = { opts };\nall.opts.method = "POST";',
    "through-a-destructured-name": 'const { inner } = { inner: opts };\ninner.method = "POST";',
    "through-a-branch": 'const other = window.on ? opts : window.other;\nother.method = "POST";',
    "by-a-program-function": 'function patch(o) {\n  o.method = "POST";\n}\npatch(opts);',
    "by-arguments": 'function patch(o) {\n  arguments[0].method = "POST";\n}\npatch(opts);',
    "fill-of-a-missing-method": 'opts.method ||= "POST";',
    "upper-cased-default-of-a-missing-method": 'opts.method = (opts.method || "post").toUpperCase();',
    "upper-cased-other-member": "opts.method = opts.verb.toUpperCase();",
}
# Writes that leave `method` as the literal has it.
OTHER_WRITES = {
    "untouched": "",
    # Taking a member from an object that gives none leaves the default.
    "deleted-method": "delete opts.method;",
    "reflect-delete": 'Reflect.deleteProperty(opts, "method");',
    "headers": "opts.headers = {};",
    "body": 'opts.body = "x";',
    "into-headers": 'opts.headers["method"] = "x";\nopts.headers.method = "x";',
    "element": 'opts["headers"] = {};',
    "constant-key": 'const K = "headers";\nopts[K] = {};',
    "deleted": "delete opts.body;",
    "targets": '[opts.body] = ["x"];\nfor (opts.body of ["x"]);',
    "assign": 'Object.assign(opts, { headers: {} }, { body: "x" });',
    "assign-const": "const more = { headers: {} };\nmore.body = 1;\nObject.assign(opts, more);",
    "assign-into-headers": "Object.assign(opts.headers, window.extra);",
    "define-property": 'Object.defineProperty(opts, "headers", { value: {} });',
    "define-properties": "Object.defineProperties(opts, { body: { value: 1 } });",
    "reflect-set": 'Reflect.set(opts, "body", 1);',
    "assign-undefined": "Object.assign(opts, window.b ? { body: window.b } : undefined);",
    "assign-null": "Object.assign(opts, window.b ? { body: window.b } : null);",
    "assign-void": "Object.assign(opts, void 0, null, undefined);",
    "another-object-of-the-name": 'export const post = (opts) => { opts.method = "POST"; };',
    "read": "window.log(opts.method, opts);",
    "write-of-the-default": 'opts.method = "GET";',
    "fill-of-the-default": 'opts.method ||= "GET";',
    "upper-cased-default": (
        'opts.method = opts.method?.toUpperCase();\nopts.method = (opts.method ?? "get").toUpperCase();'
    ),
    # Not followed: the program does not declare the function.
    "by-a-function": "patch(opts);",
}


def _init_case(write: str, *, literal: str = "{}", call: str = 'fetch("/api/items", opts);') -> str:
    return f"export {{}};\nconst opts = {literal};\n{write}\n{call}\n"


# Ways the written object reaches the call.
INIT_READS = {
    "deleted-from-a-literal": _init_case("delete opts.method;", literal='{ method: "POST" }'),
    "reflect-deleted-from-a-literal": _init_case(
        'Reflect.deleteProperty(opts, "method");', literal='{ method: "POST" }'
    ),
    "alias": _init_case('opts.method = "POST";\nconst other = opts;', call='fetch("/api/items", other);'),
    "written-alias": _init_case('const other = opts;\nother.method = "POST";', call='fetch("/api/items", other);'),
    "spread": _init_case('opts.method = "POST";', call='fetch("/api/items", { ...opts });'),
    "spread-in-a-const": _init_case(
        'opts.method = "POST";\nconst all = { ...opts, headers: {} };', call='fetch("/api/items", all);'
    ),
    "branch": _init_case('opts.method = "POST";', call='fetch("/api/items", window.on ? opts : undefined);'),
    "fallback": _init_case('opts.method = "POST";', call='fetch("/api/items", window.init ?? opts);'),
    "spread-of-the-files-own-undefined": _init_case(
        'const undefined = { method: "POST" };', call='fetch("/api/items", { method: "PUT", ...undefined });'
    ),
    "written-after-the-call": _init_case("", call='fetch("/api/items", opts);\nopts.method = "POST";'),
    "literal-method": _init_case('opts.method = "PUT";', literal='{ method: "POST" }'),
    "written-conditional": (
        'export {};\nconst opts = window.on ? {} : {};\nopts.method = "POST";\nfetch("/api/items", opts);\n'
    ),
}
KEPT_LITERALS = {
    "method-then-headers": _init_case("opts.headers = {};", literal='{ method: "POST" }'),
    "filled": _init_case(
        'opts.method ||= "PUT";\nopts.method ??= "PUT";\nopts.method = opts.method || "PUT";\n'
        'if (!opts.method) {\n  opts.method = "PUT";\n}',
        literal='{ method: "POST" }',
    ),
    "upper-cased": _init_case(
        "opts.method = opts.method.toUpperCase();\nopts.method = opts.method?.toUpperCase();\n"
        'opts.method = (opts.method || "GET").toUpperCase();',
        literal='{ method: "post" }',
    ),
    "beside-a-spread-with-headers": _init_case(
        "opts.headers = {};", call='fetch("/api/items", { method: "POST", ...opts });'
    ),
    **{
        f"beside-a-spread-that-may-be-{name}": _init_case(
            "", call=f'fetch("/api/items", {{ method: "POST", ...(window.b ? {{ body: window.b }} : {nothing}) }});'
        )
        for name, nothing in {
            "undefined": "undefined",
            "null": "null",
            "false": "false",
            "zero": "0",
            "empty": '""',
            "void": "void 0",
        }.items()
    },
}


def _init_methods(scan_tree: Callable[..., Scan]) -> Scan:
    tree = {
        **{f"written/{name}.js": _init_case(write) for name, write in METHOD_WRITES.items()},
        **{f"other/{name}.js": _init_case(write) for name, write in OTHER_WRITES.items()},
        **{f"read/{name}.js": source for name, source in INIT_READS.items()},
        **{f"kept/{name}.js": source for name, source in KEPT_LITERALS.items()},
    }
    return scan_tree(tree, JS_FRONTEND)


def _method_in(scan: Scan, rel: str) -> tuple[str, str, list[str], int]:
    [call] = [c for c in scan.calls if c["file"] == f"frontend/{rel}"]
    limits = [p for p in scan.kinds("unresolved_http_method") if p.file == f"frontend/{rel}"]
    return call["method"], call["method_source"], [render(u) for u in call["urls"]], len(limits)


UNKNOWN_METHOD = ("UNKNOWN", "unresolved", ["/api/items"], 1)


@pytest.mark.parametrize("name", METHOD_WRITES)
def test_a_write_that_may_change_an_init_objects_method_leaves_it_unknown(
    scan_tree: Callable[..., Scan], name: str
) -> None:
    assert _method_in(_init_methods(scan_tree), f"written/{name}.js") == UNKNOWN_METHOD


@pytest.mark.parametrize("name", OTHER_WRITES)
def test_a_write_that_leaves_an_init_objects_method_keeps_it(scan_tree: Callable[..., Scan], name: str) -> None:
    assert _method_in(_init_methods(scan_tree), f"other/{name}.js") == ("GET", "default", ["/api/items"], 0)


@pytest.mark.parametrize("name", INIT_READS)
def test_a_written_init_object_is_unknown_however_it_reaches_the_call(
    scan_tree: Callable[..., Scan], name: str
) -> None:
    assert _method_in(_init_methods(scan_tree), f"read/{name}.js") == UNKNOWN_METHOD


@pytest.mark.parametrize("name", KEPT_LITERALS)
def test_a_literal_method_stays_beside_writes_of_other_members(scan_tree: Callable[..., Scan], name: str) -> None:
    assert _method_in(_init_methods(scan_tree), f"kept/{name}.js") == ("POST", "init", ["/api/items"], 0)


def test_an_exported_init_object_is_written_from_any_file(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "lib/written.js": 'export const opts = {};\nopts.method = "POST";\n',
        "lib/plain.js": "export const opts = {};\n",
        "app/a.js": 'import { opts } from "../lib/written.js";\nfetch("/api/items", opts);\n',
        "app/b.js": 'import { opts } from "../lib/plain.js";\nopts.method = "POST";\nfetch("/api/items", opts);\n',
    }
    scan = scan_tree(tree, JS_FRONTEND)
    assert _method_in(scan, "app/a.js") == UNKNOWN_METHOD
    assert _method_in(scan, "app/b.js") == UNKNOWN_METHOD


@pytest.mark.parametrize("method_property", [None, "method", "verb"])
def test_an_options_client_reads_no_method_from_a_written_options_object(
    scan_tree: Callable[..., Scan], method_property: str | None
) -> None:
    name = method_property or "method"
    use = (
        'import { downloadExport } from "../lib/download.js";\n'
        f'const written = {{ url: "/api/a" }};\nwritten.{name} = "POST";\ndownloadExport(written);\n'
        'const plain = { url: "/api/b" };\nplain.headers = {};\ndownloadExport(plain);\n'
    )
    tree = {"lib/download.js": "export function downloadExport(options) {}\n", "app/use.js": use}
    spec = replace(DOWNLOAD_SPEC, module="frontend/lib/download.js", method_property=method_property)
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(spec,)))
    assert [(c["line"], c["method"]) for c in scan.calls] == [(4, "UNKNOWN"), (7, "GET")]
    assert [p.line for p in scan.kinds("unresolved_http_method")] == [4]


def _client_of(body: str, *, name: str = "requestJson") -> str:
    return f"export function {name}(url, init) {{\n{body}\n}}\n"


def _call_client(name: str, *, default_method: str = "GET") -> ClientSpec:
    module = f"frontend/lib/{name}.js"
    return ClientSpec(kind="call", module=module, export=name, url_arg=0, init_arg=1, default_method=default_method)


def _calls_of(scan: Scan, client: str) -> list[tuple[str, str]]:
    """Each call of ``client``'s method, and its URL."""
    return [(c["method"], render(u)) for c in scan.calls if c["client"] == client for u in c["urls"]]


def test_a_configured_clients_request_with_a_written_copy_of_its_init_is_its_own(
    scan_tree: Callable[..., Scan],
) -> None:
    client = _client_of("  const copy = { ...init };\n  copy.WRITTEN = 1;\n  return fetch(url, copy);")
    use = 'import { requestJson } from "../lib/requestJson.js";\nrequestJson("/api/a", { headers: {} });\n'
    frontend = replace(JS_FRONTEND, clients=(FETCH_SPEC, _call_client("requestJson")))
    for written, method in (("headers", "GET"), ("method", "UNKNOWN")):
        tree = {"lib/requestJson.js": client.replace("WRITTEN", written), "app/use.js": use}
        scan = scan_tree(tree, frontend)
        assert _calls_of(scan, "requestJson") == [(method, "/api/a")]
        assert scan.kinds("unresolved_frontend_path") == []


def test_a_client_that_changes_its_init_names_the_client_and_the_change(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "lib/requestJson.js": _client_of('  return fetch(url, { ...init, method: "PUT" });'),
        "app/use.js": (
            'import { requestJson } from "../lib/requestJson.js";\n'
            'requestJson("/api/a");\nrequestJson("/api/b", { headers: {} });\n'
        ),
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, _call_client("requestJson"))))
    why = 'the init is changed inside requestJson, `method: "PUT"` at frontend/lib/requestJson.js:2'
    said = [p.message for p in scan.kinds("unresolved_http_method")]
    assert len(said) == 2, said
    assert all(why in message for message in said), said


@pytest.mark.parametrize(
    "aside",
    [
        pytest.param('  fetch(url, { method: "HEAD" });', id="a preflight"),
        pytest.param('  fetch("/api/login", { ...init, method: "POST" });', id="another URL"),
        pytest.param('  const LOGIN = "/api/login";\n  fetch(LOGIN, { ...init, method: "POST" });', id="a const URL"),
        pytest.param('  fetch("/api/log", { method: "POST", body: init?.method });', id="a log"),
    ],
)
def test_a_request_of_its_own_beside_the_clients_leaves_the_callers_method(
    scan_tree: Callable[..., Scan], aside: str
) -> None:
    tree = {
        "lib/requestJson.js": _client_of(aside + "\n  return fetch(url, init);"),
        "app/use.js": (
            'import { requestJson } from "../lib/requestJson.js";\nrequestJson("/api/a", { method: "DELETE" });\n'
        ),
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, _call_client("requestJson"))))
    assert _calls_of(scan, "requestJson") == [("DELETE", "/api/a")]


# Each body of a client a caller asks a DELETE of: the method its row states, and the lines where the client's own
# request is reported.
OWN_REQUESTS: dict[str, tuple[str, str, list[int]]] = {
    "a new init that sets a method": ('  return fetch(url, { method: "PUT" });', "UNKNOWN", []),
    "a new init that passes it on": ("  return fetch(url, { method: init.method });", "DELETE", []),
    "a new init without one": ("  return fetch(url, { headers: init.headers });", "UNKNOWN", []),
    "no init": ("  return fetch(url);", "UNKNOWN", []),
    "a const init written from its own": (
        "  const o = { headers: {} };\n  o.method = init.method;\n  return fetch(url, o);",
        "DELETE",
        [],
    ),
    "a copy as a preflight": ('  fetch(url, { ...init, method: "HEAD" });\n  return fetch(url, init);', "DELETE", [2]),
    "a new init as a preflight": ('  fetch(url, { method: "OPTIONS" });\n  return fetch(url, init);', "DELETE", [2]),
    "a HEAD that is all it sends": ('  return fetch(url, { method: "HEAD" });', "UNKNOWN", []),
    "a HEAD returned for other callers": (
        '  if (init.probe) return fetch(url, { ...init, method: "HEAD" });\n  return fetch(url, init);',
        "DELETE",
        [],
    ),
    "a count of its arguments": (
        "  if (arguments.length > 1) init.x = 1;\n  return fetch(url, init);",
        "DELETE",
        [],
    ),
    "a new init behind a host prefix": ('  return fetch(`${window.API}${url}`, { method: "PUT" });', "UNKNOWN", [2]),
    "an init a call makes": ("  return fetch(url, build(init));", "DELETE", [2]),
    "a spread that cannot be read": ("  return fetch(url, { ...defaults(), headers: init.headers });", "UNKNOWN", []),
    "a fallback for no init": ("  return fetch(url, init || { headers: {} });", "DELETE", []),
    "a chain of fallbacks for no init": ("  return fetch(url, init ?? window.defaults ?? {});", "DELETE", []),
    "a fallback for a flag": ("  return fetch(url, (window.flag && init) || { headers: {} });", "UNKNOWN", []),
    "a fallback for a chosen init": ("  return fetch(url, (window.flag ? init : undefined) ?? {});", "UNKNOWN", []),
}
# A choice between the caller's init and nothing, or something else, on a condition that is not the init itself may
# drop the init: whatever names, spreads and functions it goes through.
DROPPING_CHOICES = {
    "and": ("", "window.flag && init"),
    "and spread": ("", "{ ...(window.flag && init) }"),
    "and by a name, spread": ("const a = window.flag && init;", "{ ...a }"),
    "and by a name, with a fallback": ("const a = window.flag && init;", "a || {}"),
    "and by two names": ("const a = window.flag && init;\n  const b = a || {};", "b"),
    "and by a name": ("const a = window.flag && init;", "a"),
    "and by a name, tested": ("const a = window.flag && init;", "a ? a : {}"),
    "and by a name, as the test": ("const has = window.flag && init;", "has ? init : {}"),
    "and assigned to the init": ("init = window.flag && init;", "init"),
    "and in an Object.assign": ("", "Object.assign({}, window.flag && init)"),
    "and spread beside another entry": ("", "{ ...(window.flag && init), headers: {} }"),
    "the init and something else": ("", "init && window.flag"),
    "a member of the init and the init": ("", "init.headers && init"),
    "a flag or the init": ("", "window.flag || init"),
    "a default or the init": ("", "window.defaults ?? init"),
    "a flag, else a default": ("", "window.flag ? init : window.defaults"),
    "a flag, else an empty copy": ("", "window.flag ? { ...init } : { headers: {} }"),
    "assigned under a flag": ("let a;\n  if (window.flag) a = init;", "a"),
    "assigned under a flag over an empty init": ("let a = {};\n  if (window.flag) a = init;", "a"),
    "assigned under a flag, with a fallback": ("let a;\n  if (window.flag) a = init;", "a || {}"),
    "assigned in a switch": ("let a;\n  switch (window.flag) {\n    case 1:\n      a = init;\n  }", "a"),
    "through a helper": ("const pick = (o) => window.flag && o;", "pick(init)"),
    "through a helper that may not return": (
        "const pick = (o) => {\n    if (window.flag) return o;\n  };",
        "pick(init)",
    ),
    "read by its method": ("const a = window.flag && init;", "{ method: a?.method }"),
    "held by a member": ("const o = { i: window.flag && init };", "o.i"),
    "assigned where a value is": ("init &&= window.flag && init;", "init"),
    "taken apart for its method": ("const a = window.flag && init;\n  const { method } = a || {};", "{ method }"),
}
KEEPING_CHOICES = {
    "or": ("", "init || {}"),
    "nullish": ("", "init ?? {}"),
    "the init and the init": ("", "init && init"),
    "the init as the test": ("", "init ? init : {}"),
    "not undefined": ("", "init !== undefined ? init : {}"),
    "not null": ("", "init != null ? init : {}"),
    "undefined first": ("", "undefined === init ? {} : init"),
    "an object by typeof": ("", 'typeof init === "object" ? init : {}'),
    "undefined by typeof": ("", 'typeof init === "undefined" ? {} : init'),
    "as a boolean": ("", "Boolean(init) ? init : {}"),
    "negated twice": ("", "!!init ? init : {}"),
    "or spread": ("", "{ ...(init || {}) }"),
    "or by a name": ("const a = init || {};", "a"),
    "or by a name, as the test": ("const a = init || {};", "a ? a : {}"),
    "a test by a name": ("const has = !!init;", "has ? init : {}"),
    "defaulted when missing": ("if (!init) init = {};", "init"),
    "left without it when missing": ('if (typeof init === "undefined") return fetch(url);', "init"),
    "the init and a copy": ("", "init && { ...init, headers: {} }"),
    "a copy either way": ("", "init ? { ...init, headers: {} } : { headers: {} }"),
    "assigned where the init is given": ("let a;\n  if (init) a = init;", "a"),
    "assigned where it is not undefined": ("let a;\n  if (init !== undefined) a = init;", "a"),
    "through a helper that gives it back": ("const id = (o) => o;", "id(init) || {}"),
    "held by a member": ("const o = { i: init || {} };", "o.i"),
    "assigned either way": ("let a;\n  if (window.flag) a = init;\n  else a = { ...init };", "a"),
    "assigned in a try": ("let a;\n  try {\n    a = init;\n  } catch {}", "a"),
    "the init or a default": ("", "init || window.defaults"),
    "a flag, either way the init": ("", "window.flag ? init : init"),
    "spread again under a flag": ("", "{ ...init, ...(window.flag && init) }"),
    "headers added under a flag": ("", "{ ...init, ...(window.flag && { headers: {} }) }"),
    "through a helper with a default": ("const copy = (o) => o || {};", "copy(init)"),
    "through a helper that returns either way": (
        "const pick = (o) => {\n    if (window.flag) return o;\n    else return { ...o };\n  };",
        "pick(init)",
    ),
    "read by its method": ("const a = init || {};", "{ method: a.method }"),
}
OWN_REQUESTS |= {
    f"{kind}: {name}": (f"  {before}\n  return fetch(url, {init});", method, [])
    for kind, method, choices in (("drops", "UNKNOWN", DROPPING_CHOICES), ("keeps", "DELETE", KEEPING_CHOICES))
    for name, (before, init) in choices.items()
}

# The ways a client reaches the built-in `fetch`, around the same request: {init} stands for the init it passes.
BUILTIN_FETCHES = {
    "bare": "  return fetch(url, {init});",
    "window": "  return window.fetch(url, {init});",
    "globalThis": "  return globalThis.fetch(url, {init});",
    "self by its key": '  return self["fetch"](url, {init});',
    "optional": "  return globalThis.fetch?.(url, {init});",
    "after a comma": "  return (0, fetch)(url, {init});",
    "under another name": "  const send = fetch;\n  return send(url, {init});",
    "bound": "  const send = window.fetch.bind(window);\n  return send(url, {init});",
    "taken apart": "  const { fetch: send } = window;\n  return send(url, {init});",
    "a fallback": "  const send = window.custom || fetch;\n  return send(url, {init});",
    "through call": "  return fetch.call(globalThis, url, {init});",
    "of a Request": "  return fetch(new Request(url, {init}));",
    "of a Request held": "  const made = new Request(url, {init});\n  return fetch(made);",
    "of a global object held": "  const scope = window;\n  return scope.fetch(url, {init});",
}
# A `fetch` call that is configured reports the URL it cannot read from a `Request`.
OWN_REQUESTS |= {
    f"{name}, {sent}": (
        body.replace("{init}", init),
        method,
        {"of a Request": [2], "of a Request held": [3]}.get(name, []),
    )
    for name, body in BUILTIN_FETCHES.items()
    for sent, init, method in (
        ("another method", '{ ...init, method: "PUT" }', "UNKNOWN"),
        ("the init", "init", "DELETE"),
    )
}


DROPPED_INITS = {
    "no-init": ("  return fetch(url);", "requestJson does not pass the init on, `fetch(url)`"),
    "undefined": ("  return fetch(url, undefined);", "requestJson does not pass the init on, `undefined`"),
    "other-members": (
        "  return fetch(url, { headers: init.headers });",
        "requestJson does not pass the init's method on, `{ headers: init.headers }`",
    ),
    "rest-without-method": (
        "  const { method, ...rest } = init;\n  return fetch(url, rest);",
        "requestJson does not pass the init's method on, `method`",
    ),
}


@pytest.mark.parametrize(("body", "why"), DROPPED_INITS.values(), ids=DROPPED_INITS)
def test_a_client_that_does_not_pass_the_init_on_says_so(scan_tree: Callable[..., Scan], body: str, why: str) -> None:
    tree = {
        "lib/requestJson.js": _client_of(body),
        "app/use.js": (
            'import { requestJson } from "../lib/requestJson.js";\nrequestJson("/api/a", { method: "DELETE" });\n'
        ),
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, _call_client("requestJson"))))
    [limitation] = scan.kinds("unresolved_http_method")
    assert f"({why} at frontend/lib/requestJson.js:" in limitation.message


# The built-in `fetch` is a client's request whether or not a config names it; only a config makes it report.
@pytest.mark.parametrize("beside", [(FETCH_SPEC,), ()], ids=["beside-fetch", "alone"])
@pytest.mark.parametrize(("body", "method", "reported"), OWN_REQUESTS.values(), ids=OWN_REQUESTS)
def test_a_clients_own_request_is_read_from_the_init_it_makes(
    scan_tree: Callable[..., Scan], body: str, method: str, reported: list[int], beside: tuple[ClientSpec, ...]
) -> None:
    tree = {
        "lib/requestJson.js": _client_of(body),
        "app/use.js": (
            'import { requestJson } from "../lib/requestJson.js";\nrequestJson("/api/a", { method: "DELETE" });\n'
        ),
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(*beside, _call_client("requestJson"))))
    assert _calls_of(scan, "requestJson") == [(method, "/api/a")]
    assert [p.line for p in scan.kinds("unresolved_frontend_path")] == (reported if beside else [])
    if not beside:
        assert [c["client"] for c in scan.calls] == ["requestJson"]


@pytest.mark.parametrize(("written", "reported"), [("method", False), ("headers", False), ("url", True)])
def test_an_options_client_writes_its_url_only_through_that_property(
    scan_tree: Callable[..., Scan], written: str, reported: bool
) -> None:
    client = ClientSpec(
        kind="options",
        module="frontend/lib/send.js",
        export="send",
        options_arg=0,
        url_property="url",
        method_property="method",
    )
    tree = {
        "lib/send.js": f'export function send(options) {{\n  options.{written} = "PUT";\n'
        "  return fetch(options.url, options);\n}\n",
        "app/use.js": 'import { send } from "../lib/send.js";\nsend({ url: "/api/a" });\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert bool(scan.kinds("unresolved_frontend_path")) == reported


def test_an_instances_request_member_makes_its_own_request(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "lib/http.js": "export const http = {\n  request: (o) => fetch(o.url, { method: o.method }),\n};\n",
        "app/use.js": 'import { http } from "../lib/http.js";\nhttp.request({ url: "/api/a", method: "DELETE" });\n',
    }
    spec = ClientSpec(kind="instance", module="frontend/lib/http.js", export="http", base_path="")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, spec)))
    assert _calls_of(scan, "http") == [("DELETE", "/api/a")]
    assert scan.kinds("unresolved_frontend_path") == []


# Each calls the other; only `pong` sets a method, and `ping` reaches it.
PING = 'import { pong } from "./pong.js";\n' + _client_of(
    "  if (init?.again) return pong(url, init);\n  return fetch(url, init);", name="ping"
)
PONG = 'import { ping } from "./ping.js";\n' + _client_of(
    '  if (init?.never) return ping(url, init);\n  return fetch(url, { ...init, method: "PUT" });', name="pong"
)


@pytest.mark.parametrize("first", ["ping", "pong"])
def test_two_clients_that_call_each_other_read_the_same_whichever_is_asked_first(
    scan_tree: Callable[..., Scan], first: str
) -> None:
    second = "pong" if first == "ping" else "ping"
    tree = {
        "lib/ping.js": PING,
        "lib/pong.js": PONG,
        "app/use.js": (
            'import { ping } from "../lib/ping.js";\nimport { pong } from "../lib/pong.js";\n'
            f'{first}("/api/{first}", {{ headers: {{}} }});\n{second}("/api/{second}", {{ headers: {{}} }});\n'
        ),
    }
    clients = (FETCH_SPEC, _call_client("ping"), _call_client("pong"))
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=clients))
    # Neither init has `again`, so `ping` requests with its own.
    assert sorted((c["client"], c["method"]) for c in scan.calls) == [("ping", "GET"), ("pong", "UNKNOWN")]


# What a configured client does with its init, and the method it sends for each init a wrapper over it may give: None
# for no init at all, "{}" for one without a method.
INNER_CLIENTS = {
    "passes": ("  return fetch(url, init);", {None: "GET", "{}": "GET", "DELETE": "DELETE"}),
    "fills": (
        '  init = init || {};\n  init.method = init.method || "GET";\n  return fetch(url, init);',
        {None: "GET", "{}": "GET", "DELETE": "DELETE"},
    ),
    "copies": ('  return fetch(url, { ...init, method: "PUT" });', {None: "PUT", "{}": "PUT", "DELETE": "PUT"}),
    "writes": (
        '  init = init || {};\n  init.method = "PUT";\n  return fetch(url, init);',
        {None: "PUT", "{}": "PUT", "DELETE": "PUT"},
    ),
    "defaults": ('  return fetch(url, init || { method: "PUT" });', {None: "PUT", "{}": "GET", "DELETE": "DELETE"}),
    "rebuilds": (
        '  return fetch(url, { method: "PUT", headers: init?.headers });',
        {None: "PUT", "{}": "PUT", "DELETE": "PUT"},
    ),
    "drops": ("  return fetch(url, { headers: init?.headers });", {None: "GET", "{}": "GET", "DELETE": "GET"}),
    "hands": (
        "  return fetch(url, { method: init?.method, headers: init?.headers });",
        {None: "GET", "{}": "GET", "DELETE": "DELETE"},
    ),
    "helps": (
        '  const withPut = (o) => ({ ...o, method: "PUT" });\n  return fetch(url, withPut(init));',
        {None: "PUT", "{}": "PUT", "DELETE": "PUT"},
    ),
    "probes": (
        '  fetch(url, { ...init, method: "HEAD" });\n  return fetch(url, init);',
        {None: "GET", "{}": "GET", "DELETE": "DELETE"},
    ),
}
# Each wrapper over such a client: the init it passes on; "its own" is the one its callers give.
OUTER_WRAPPERS = {"its-own": "its own", "none": None, "headers": "{}", "method": "DELETE"}
OUTER_ARGUMENT = {"its own": ", init", None: "", "{}": ", { headers: {} }", "DELETE": ', { method: "DELETE" }'}


def test_init_proposes_a_wrapper_over_a_client_only_where_routes_reads_its_calls(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    tree, outer, proposed = dict[str, str](), dict[str, str | None](), set[str]()
    sends = dict[str, tuple[str, str]]()
    for (name, (body, sent)), (shape, given) in product(INNER_CLIENTS.items(), OUTER_WRAPPERS.items()):
        wrapper = f"{name}_{shape.replace('-', '_')}"
        tree[f"lib/{name}.js"] = _client_of(body, name=name)
        params = "url, init" if given == "its own" else "url"
        tree[f"lib/{wrapper}.js"] = (
            f'import {{ {name} }} from "./{name}.js";\n'
            f"export function {wrapper}({params}) {{\n  return {name}(url{OUTER_ARGUMENT[given]});\n}}\n"
        )
        head = f'import {{ {wrapper} }} from "../lib/{wrapper}.js";\n'
        if given == "its own":
            calls = [
                ("", sent[None]),
                (', { method: "POST" }', "POST" if sent["DELETE"] == "DELETE" else sent["DELETE"]),
            ]
            if all(sent[x] == sent_to for x, sent_to in ((None, "GET"), ("DELETE", "DELETE"))):
                proposed.add(wrapper)
        else:
            calls = [("", sent[given])]
            # A wrapper is proposed with the method it sends; a client that sends another than asked proposes none.
            if sent[given] == (given if given == "DELETE" else "GET"):
                proposed.add(wrapper)
        for number, (argument, method) in enumerate(calls):
            tree[f"app/{wrapper}_{number}.js"] = f'{head}{wrapper}("/api/x"{argument});\n'
            sends[f"frontend/app/{wrapper}_{number}.js"] = (wrapper, method)
        outer[wrapper] = given
    inner = [_call_client(name) for name in INNER_CLIENTS]
    write_tree(repo, tree)
    frontend = replace(JS_FRONTEND, clients=(FETCH_SPEC, *inner))
    scan = route_map.scan_frontend(repo, frontend, typescript_toolchain, propose_wrappers=True)
    assert isinstance(scan, route_map.FrontendScan), scan
    assert {w.export for w in scan.wrappers} == proposed
    refused = {r.name: r.why for r in scan.refused_wrappers}
    assert refused.keys() == outer.keys() - proposed
    changed = ("the init is changed inside", "does not pass the init", "a write to `init` at")
    assert all(any(said in why for said in changed) for why in refused.values()), refused
    # A refused wrapper written by hand, whose calls give its init, must not be read with a method it does not send.
    by_hand = [_call_client(w) for w, given in outer.items() if w not in proposed and given == "its own"]
    written = [
        ClientSpec(
            kind="call",
            module=f"frontend/lib/{w.export}.js",
            export=w.export,
            url_arg=w.url_arg,
            init_arg=w.init_arg,
            default_method=w.default_method,
        )
        for w in scan.wrappers
    ]
    frontend = replace(JS_FRONTEND, clients=(FETCH_SPEC, *inner, *written, *by_hand))
    read = route_map.scan_frontend(repo, frontend, typescript_toolchain)
    assert isinstance(read, route_map.FrontendScan), read
    rows = {c["file"]: (c["client"], c["method"]) for c in read.calls if c["file"] in sends}
    hand = {w.export for w in by_hand}
    wrong = {
        file: (row, sends[file])
        for file, row in rows.items()
        if row != sends[file] and not (row[0] in hand and row[1] == "UNKNOWN")
    }
    assert rows.keys() == {f for f, (w, _) in sends.items() if w in proposed | hand}, wrong
    assert not wrong, wrong


def test_a_written_init_object_is_unknown_in_a_typescript_file_too(scan_tree: Callable[..., Scan]) -> None:
    source = (
        "export {};\n"
        'const written: RequestInit = {};\nwritten.method = "POST";\nfetch("/api/items", written);\n'
        'const kept: RequestInit = {};\nkept.body = "x";\nfetch("/api/items", kept as RequestInit);\n'
        'const cast: RequestInit = {};\n(Object as any).assign(cast, { method: "PUT" });\nfetch("/api/items", cast);\n'
    )
    scan = scan_tree({"app/use.ts": source}, JS_FRONTEND)
    assert [(c["line"], c["method"]) for c in scan.calls] == [(4, "UNKNOWN"), (7, "GET"), (10, "UNKNOWN")]


# `ky` and `axios` take the URL first too: each call, and the row it gives.
URL_FIRST_CALLS = {
    'ky("/api/a");': ("GET", "/api/a"),
    'ky("/api/b", { method: "put" });': ("PUT", "/api/b"),
    'axios("/api/c");': ("GET", "/api/c"),
    'axios("/api/d", { method: "post" });': ("POST", "/api/d"),
    "const id = 1;\naxios(`/api/e/${id}`, { headers: {} });": ("GET", "/api/e/1"),
    'axios.request("/api/f", { method: "DELETE" });': ("DELETE", "/api/f"),
    'const URL_G = "/api/g";\naxios(URL_G);': ("GET", "/api/g"),
    'axios({ url: "/api/h", method: "post" });': ("POST", "/api/h"),
    'const H = { method: "PATCH" };\nky("/api/i", H);': ("PATCH", "/api/i"),
}
PACKAGE_CLIENTS = tuple(
    ClientSpec(kind="instance", package=name, export="default", base_path="") for name in ("ky", "axios")
)
PACKAGE_IMPORTS = 'import ky from "ky";\nimport axios from "axios";\n'


@pytest.mark.parametrize(("call", "row"), URL_FIRST_CALLS.items(), ids=range(len(URL_FIRST_CALLS)))
def test_a_package_instance_called_with_the_url_first_is_a_row(
    scan_tree: Callable[..., Scan], call: str, row: tuple[str, str]
) -> None:
    scan = scan_tree(
        {"app/use.js": PACKAGE_IMPORTS + call}, replace(JS_FRONTEND, clients=(FETCH_SPEC, *PACKAGE_CLIENTS))
    )
    assert [(c["method"], render(c["urls"][0]), c["kind"]) for c in scan.calls] == [(*row, "instance")]
    assert not scan.problems


# The ways a file holds a `package` client's instance, `{0}` standing for the package: each calls it the same.
_HELD_CALLS = '{0}.get("/a");\n{0}("/b", {{ method: "PUT" }});\n'
PACKAGE_HELD = {
    "a default import": 'import {0} from "{0}";\n' + _HELD_CALLS,
    "a require": 'const {0} = require("{0}");\n' + _HELD_CALLS,
    "a require's default": 'const {0} = require("{0}").default;\n' + _HELD_CALLS,
    "a namespace import": 'import * as {0} from "{0}";\n' + _HELD_CALLS,
    "a namespace's default": 'import * as ns from "{0}";\n' + _HELD_CALLS.replace("{0}", "ns.default"),
    "a require where it is called": _HELD_CALLS.replace("{0}", 'require("{0}")'),
    "a require's default where it is called": _HELD_CALLS.replace("{0}", 'require("{0}").default'),
    "a default handed on": 'const d = require("{0}").default;\nconst c = d;\n' + _HELD_CALLS.replace("{0}", "c"),
}


@pytest.mark.parametrize("package", ["axios", "ky"])
@pytest.mark.parametrize("name", PACKAGE_HELD)
def test_a_package_instance_is_read_however_it_was_taken(
    scan_tree: Callable[..., Scan], name: str, package: str
) -> None:
    spec = ClientSpec(kind="instance", package=package, export="default", base_path="")
    source = PACKAGE_HELD[name].format(package)
    scan = scan_tree({"app/use.js": source}, replace(JS_FRONTEND, clients=(FETCH_SPEC, spec)))
    assert [(c["method"], render(c["urls"][0])) for c in scan.calls] == [("GET", "/a"), ("PUT", "/b")], scan.problems
    assert not scan.problems


def test_a_member_taken_from_a_required_default_is_reported(scan_tree: Callable[..., Scan]) -> None:
    spec = ClientSpec(kind="instance", package="axios", export="default", base_path="")
    source = 'const { post } = require("axios").default;\npost("/a");\n'
    scan = scan_tree({"app/use.js": source}, replace(JS_FRONTEND, clients=(FETCH_SPEC, spec)))
    assert not scan.calls
    assert ["(client_reference_not_called)" in p.message for p in scan.problems] == [True], scan.problems


def test_a_namespace_of_a_package_whose_default_is_no_instance_stays_a_namespace(
    scan_tree: Callable[..., Scan],
) -> None:
    spec = ClientSpec(kind="instance", package="superagent", export="default", base_path="")
    source = 'import * as agent from "superagent";\nagent.get("/a");\n'
    scan = scan_tree({"app/use.js": source}, replace(JS_FRONTEND, clients=(FETCH_SPEC, spec)))
    assert not scan.calls
    assert not scan.problems


# What a client makes of the URL-first call inside it, and the method its caller then gets.
URL_FIRST_CLIENTS = {
    "ky-forced": ('return ky(url, { ...o, method: "PUT" });', "UNKNOWN"),
    "axios-forced": ('return axios(url, { ...o, method: "PUT" });', "UNKNOWN"),
    "ky-dropped": ("return ky(url);", "UNKNOWN"),
    "axios-dropped": ("return axios(url);", "UNKNOWN"),
    "axios-dropped-template": ("return axios(`${url}`);", "UNKNOWN"),
    "ky-passed": ("return ky(url, o);", "POST"),
    "axios-copied": ("return axios(url, { ...o, headers: {} });", "POST"),
    "axios-object": ("return axios({ url, ...o });", "POST"),
}


@pytest.mark.parametrize(("body", "method"), URL_FIRST_CLIENTS.values(), ids=URL_FIRST_CLIENTS)
def test_a_client_is_read_through_a_url_first_call(scan_tree: Callable[..., Scan], body: str, method: str) -> None:
    tree = {
        "lib/api.js": f"{PACKAGE_IMPORTS}export function api(url, o) {{\n  {body}\n}}\n",
        "app/use.js": 'import { api } from "../lib/api.js";\napi("/api/a", { method: "POST" });\n',
    }
    api = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, api, *PACKAGE_CLIENTS)))
    assert _methods_by_path(scan) == {"/api/a": method}
    assert not scan.kinds("unresolved_frontend_path")


# A client that is its module's default export, written as an expression.
DEFAULT_CLIENTS = {
    "arrow": "export default (url, o) => fetch(url, { ...o, method: 'PUT' });\n",
    "function": "export default async function (url, o) {\n  return fetch(url, { ...o, method: 'PUT' });\n}\n",
    "given": "const memo = (f) => f;\nexport default memo((url, o) => fetch(url, { ...o, method: 'PUT' }));\n",
    "through-a-barrel": "export { default } from './inner.js';\n",
}


@pytest.mark.parametrize("module", DEFAULT_CLIENTS.values(), ids=DEFAULT_CLIENTS)
def test_a_default_export_client_is_read(scan_tree: Callable[..., Scan], module: str) -> None:
    tree = {
        "lib/api.js": module,
        "lib/inner.js": "export default (url, o) => fetch(url, { ...o, method: 'PUT' });\n",
        "app/use.js": 'import request from "../lib/api.js";\nrequest("/api/a");\n',
    }
    if "inner.js" not in module:
        del tree["lib/inner.js"]
    api = ClientSpec(kind="call", module="frontend/lib/api.js", export="default", url_arg=0, init_arg=1)
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, api)))
    assert _methods_by_path(scan) == {"/api/a": "UNKNOWN"}, scan.problems
    assert not scan.kinds("unresolved_frontend_path")


# The ways an expression is written without changing its value, `{}` standing for it.
SAME_VALUE = {
    "parentheses": "({})",
    "as": "{} as any",
    "asserted": "<any>{}",
    "satisfies": "{} satisfies unknown",
    "non-null": "({})!",
    "awaited": "await {}",
    "branch": "globalThis.off ? null : {}",
    "fallback": "null ?? {}",
    "assigned": "(globalThis.last = {})",
}


@pytest.mark.parametrize("spelled", SAME_VALUE.values(), ids=SAME_VALUE)
def test_a_value_is_followed_however_it_is_wrapped(scan_tree: Callable[..., Scan], spelled: str) -> None:
    """An object keeps its name, a copy its client's init, and a preflight its return, through any wrapper."""

    def wrap(value: str) -> str:
        return spelled.format(value)

    force = 'const force = (o: any) => {\n  o.method = "PUT";\n};\n'
    tree = {
        "app/named.ts": (
            f'export {{}};\n{force}const E = {wrap('{ method: "GET" }')};\nforce(E);\nfetch("/api/named", E);\n'
        ),
        "lib/copy.ts": f"{force}export async function copy(url: string, init?: any) {{\n"
        f"  const o = {wrap('{ ...init }')};\n  force(o);\n  return fetch(url, o);\n}}\n",
        "lib/head.ts": "export async function head(url: string, init?: any) {\n"
        f"  if (!(globalThis as any).unset) return {wrap('fetch(url, { method: "HEAD" })')};\n"
        "  return fetch(url, init);\n}\n",
        "app/use.ts": 'import { copy } from "../lib/copy";\nimport { head } from "../lib/head";\n'
        'copy("/api/copy");\nhead("/api/head");\n',
    }
    clients = [
        ClientSpec(kind="call", module=f"frontend/lib/{name}.ts", export=name, url_arg=0, init_arg=1)
        for name in ("copy", "head")
    ]
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, *clients)))
    assert _methods_by_path(scan) == {"/api/named": "UNKNOWN", "/api/copy": "UNKNOWN", "/api/head": "UNKNOWN"}


@pytest.mark.parametrize(("member", "method"), [("method", "UNKNOWN"), ("headers", "GET")])
def test_an_instance_request_reads_no_method_from_a_written_config(
    scan_tree: Callable[..., Scan], member: str, method: str
) -> None:
    tree = {
        "lib/http.js": 'import axios from "axios";\nexport const api = axios.create();\n',
        "app/use.js": (
            'import { api } from "../lib/http.js";\n'
            f'const config = {{ url: "/items" }};\nconfig.{member} = "post";\napi.request(config);\n'
        ),
    }
    spec = replace(AXIOS_API, module="frontend/lib/http.js")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(spec,)))
    assert [c["method"] for c in scan.calls] == [method]


# A parameter of a private method, bound to the object its call passes.
@pytest.mark.parametrize(("member", "method"), [("method", "UNKNOWN"), ("headers", "GET")])
def test_a_forwarded_init_parameter_reads_no_method_once_written(
    scan_tree: Callable[..., Scan], member: str, method: str
) -> None:
    source = (
        "export class Items {\n"
        f'  #send(url, init) {{\n    Object.assign(init, {{ {member}: "PUT" }});\n    return fetch(url, init);\n  }}\n'
        '  list() {\n    return this.#send("/api/items", {});\n  }\n}\n'
    )
    scan = scan_tree({"app/use.js": source}, JS_FRONTEND)
    assert [(c["line"], c["method"]) for c in scan.calls] == [(7, method)]


# Each object is assigned from the next eight times over: without one answer kept per object, the last is asked 8**11
# times, which outlasts the timeout set here.
def test_init_objects_assigned_down_a_chain_are_answered_once_each(
    scan_tree: Callable[..., Scan], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ts_bridge, "ROUTES_TIMEOUT_S", 30.0)
    source = "export {};\n" + "".join(f"const o{i} = {{}};\n" for i in range(12))
    source += "".join(f"Object.assign(o{i}, o{i + 1});\n" * 8 for i in range(11))
    source += 'fetch("/api/items", o0);\n'
    scan = scan_tree({"app/use.js": source}, JS_FRONTEND)
    assert [c["method"] for c in scan.calls] == ["GET"]


def _assigned_down_a_chain(length: int, last: str) -> str:
    """``o0`` to ``o<length - 1>``, each assigned from the next, and ``last`` run on the last."""
    source = "export {};\n" + "".join(f"const o{i} = {{}};\n" for i in range(length))
    source += "".join(f"Object.assign(o{i}, o{i + 1});\n" for i in range(length - 1))
    return source + last.format(f"o{length - 1}")


def _methods_by_path(scan: Scan) -> dict[str, str]:
    return {render(c["urls"][0]): c["method"] for c in scan.calls}


CHAIN_ENDS = {"nothing-written": ("", "GET"), "method-written": ('{0}.method = "POST";\n', "UNKNOWN")}


# 40 objects, more than the evaluation depth: an answer is the object's own, not one of the path that asked for it.
@pytest.mark.parametrize("order", [("o0", "o29"), ("o29", "o0")], ids=["first-object-first", "later-object-first"])
@pytest.mark.parametrize(("last", "method"), CHAIN_ENDS.values(), ids=CHAIN_ENDS)
def test_objects_assigned_down_a_long_chain_read_the_same_in_either_order(
    scan_tree: Callable[..., Scan], order: tuple[str, str], last: str, method: str
) -> None:
    source = _assigned_down_a_chain(40, last) + "".join(f'fetch("/api/{name}", {name});\n' for name in order)
    scan = scan_tree({"app/use.js": source}, JS_FRONTEND)
    assert _methods_by_path(scan) == {"/api/o0": method, "/api/o29": method}


@pytest.mark.parametrize(("last", "method"), CHAIN_ENDS.values(), ids=CHAIN_ENDS)
def test_thousands_of_objects_assigned_down_a_chain_are_read(
    scan_tree: Callable[..., Scan], monkeypatch: pytest.MonkeyPatch, last: str, method: str
) -> None:
    monkeypatch.setattr(ts_bridge, "ROUTES_TIMEOUT_S", 30.0)
    source = _assigned_down_a_chain(1000, last) + 'fetch("/api/o0", o0);\n'
    scan = scan_tree({"app/use.js": source}, JS_FRONTEND)
    assert _methods_by_path(scan) == {"/api/o0": method}


# Objects assigned over each other set nothing on each other, whichever is asked first.
@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")], ids=["a-first", "b-first"])
def test_objects_assigned_over_each_other_read_the_same_in_either_order(
    scan_tree: Callable[..., Scan], order: tuple[str, str]
) -> None:
    source = "export {};\nconst a = {};\nconst b = {};\nObject.assign(a, b);\nObject.assign(b, a);\n"
    source += "".join(f'fetch("/api/{name}", {name});\n' for name in order)
    scan = scan_tree({"app/use.js": source}, JS_FRONTEND)
    assert _methods_by_path(scan) == {"/api/a": "GET", "/api/b": "GET"}


# Each write's key is read from the object the other writes, so reading one asks about the other.
CROSSED_KEYS: dict[str, tuple[str, list[str]]] = {
    "another-member-written": ('k: "/other"', []),
    "the-read-member-written": ('k: "url"', ["url_written", "url_written"]),
}


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")], ids=["a-first", "b-first"])
@pytest.mark.parametrize(("key", "reported"), CROSSED_KEYS.values(), ids=CROSSED_KEYS)
def test_writes_keyed_by_each_others_members_read_the_same_in_either_order(
    scan_tree: Callable[..., Scan], key: str, reported: list[str], order: tuple[str, str]
) -> None:
    source = f'export {{}};\nconst a = {{ url: "/api/a", {key} }};\nconst b = {{ url: "/api/b", {key} }};\n'
    source += 'a[b.k] = "/x";\nb[a.k] = "/y";\n' + "".join(f"fetch({name}.url);\n" for name in order)
    scan = scan_tree({"app/use.js": source}, JS_FRONTEND)
    assert sorted(_methods_by_path(scan)) == ([] if reported else ["/api/a", "/api/b"])
    assert [p.kind for p in scan.problems] == ["unresolved_frontend_path"] * len(reported)


WRITTEN_URL_CLIENTS = (
    FETCH_SPEC,
    ClientSpec(kind="options", module="frontend/lib/download.js", export="download", options_arg=0, url_property="url"),
    ClientSpec(kind="instance", module="frontend/lib/http.js", export="http", base_path=""),
)
_WRITTEN_URL = 'export {};\nconst E = { url: "/api/a" };\n'
# The files, the member as the write spells it, and the file and line of the write.
WRITTEN_URLS = {
    "same-file": ({"app/use.js": _WRITTEN_URL + "E.url = window.url;\nfetch(E.url);\n"}, "E.url", "app/use.js:3"),
    "another-file": (
        {
            "lib/config.js": 'export const E = { url: "/api/a" };\n',
            "lib/patch.js": 'import { E as config } from "./config.js";\nconfig.url = window.url;\n',
            "app/use.js": 'import { E } from "../lib/config.js";\n\n\nfetch(E.url);\n',
        },
        "config.url",
        "lib/patch.js:2",
    ),
    "upper-cased": (
        {"app/use.js": _WRITTEN_URL + "E.url = E.url.toUpperCase();\nfetch(E.url);\n"},
        "E.url",
        "app/use.js:3",
    ),
    "a-call-that-writes": (
        {"app/use.js": _WRITTEN_URL + "Object.assign(E, { url: window.url });\nfetch(E.url);\n"},
        "E.url",
        "app/use.js:3",
    ),
    "options-client": (
        {
            "lib/download.js": "export function download(options) {}\n",
            "app/use.js": 'import { download } from "../lib/download.js";\nconst o = { url: "/api/a" };\n'
            "o.url = window.url;\ndownload(o);\n",
        },
        "o.url",
        "app/use.js:3",
    ),
    "instance-request": (
        {
            "lib/http.js": "export const http = {};\n",
            "app/use.js": 'import { http } from "../lib/http.js";\nconst o = { url: "/api/a" };\n'
            "o.url = window.url;\nhttp.request(o);\n",
        },
        "o.url",
        "app/use.js:3",
    ),
}


@pytest.mark.parametrize(("tree", "member", "written"), WRITTEN_URLS.values(), ids=WRITTEN_URLS)
def test_a_written_url_names_the_write(
    scan_tree: Callable[..., Scan], tree: dict[str, str], member: str, written: str
) -> None:
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=WRITTEN_URL_CLIENTS))
    assert not scan.calls
    [problem] = [p for p in scan.problems if p.file == "frontend/app/use.js"]
    assert problem.line == 4
    assert (
        f"the URL reads a member that the program writes elsewhere (`{member}`, written at frontend/{written})"
    ) in problem.message


# A function that assigns its URL parameter and returns it: (its body, its parameters, the arguments, the row's URLs).
ASSIGNED_URLS = {
    "query-not-given": ('if (q) p += "?" + q;', "p, q", '"/api/a"', ["/api/a"]),
    "query-undecided": ('if (window.on) p += "?v=1";', "p", '"/api/a"', ["/api/a", "/api/a?v=1"]),
    "part-given": ("if (id) p = `${p}/${id}`;", "p, id", '"/api/a", "7"', ["/api/a/7"]),
    "part-left-out": ("if (id) p = `${p}/${id}`;", "p, id", '"/api/a"', ["/api/a"]),
    "part-undecided": ('if (window.on) p += "/x";', "p", '"/api/a"', ["/api/a", "/api/a/x"]),
    "in-a-loop": ('for (const s of window.all) p += "/" + s;', "p", '"/api/a"', ["/api/a", "/api/a{unknown:p}"]),
    "query-in-a-loop": (
        'for (const s of window.all) p += `${p.includes("?") ? "&" : "?"}k=${s}`;',
        "p",
        '"/api/a"',
        ["/api/a", "/api/a?k={query:s}"],
    ),
    "slash-test-met": ('if (p[0] !== "/") p = "/" + p;', "p", '"/api/a"', ["/api/a"]),
    "slash-test-not-met": ('if (p.charAt(0) !== "/") p = "/" + p;', "p", '"api/a"', ["/api/a"]),
    "ends-with": ('if (!p.endsWith("/")) p += "/";', "p", '"/api/a"', ["/api/a/"]),
    "member-of-an-argument-left-out": ('if (o?.id) p += "/" + o.id;', "p, o", '"/api/a"', ["/api/a"]),
    "member-of-a-default": ('if (o.q) p += "?" + o.q;', "p, o = {}", '"/api/a"', ["/api/a"]),
    "destructured-left-out": ('if (id !== undefined) p += "/" + id;', "p, { id } = {}", '"/api/a"', ["/api/a"]),
    "branch-that-returns": ('if (window.on) { p += "/x"; return p; }', "p", '"/api/a"', ["/api/a", "/api/a/x"]),
}


@pytest.mark.parametrize(("body", "params", "args", "urls"), ASSIGNED_URLS.values(), ids=ASSIGNED_URLS)
def test_what_a_function_adds_to_its_url_parameter_is_read(
    scan_tree: Callable[..., Scan], body: str, params: str, args: str, urls: list[str]
) -> None:
    source = f"function url({params}) {{\n  {body}\n  return p;\n}}\nfetch(url({args}));\n"
    scan = scan_tree({"app/use.js": source}, JS_FRONTEND)
    assert not [p for p in scan.problems if p.is_diagnostic]
    assert sorted(set(scan.paths("app/use.js", 5))) == sorted(urls)


UNREAD_ASSIGNMENTS = {
    "replaced": 'p = p.replace("a", "b");',
    "prefix-under-an-undecided-test": 'if (window.on) p = "/v2" + p;',
    "prefix-in-a-loop": 'while (window.on) p = "/v2" + p;',
    "other-value": "if (q) p = q;",
}


@pytest.mark.parametrize("body", UNREAD_ASSIGNMENTS.values(), ids=UNREAD_ASSIGNMENTS)
def test_an_assignment_that_gives_another_url_is_named(scan_tree: Callable[..., Scan], body: str) -> None:
    source = f'function url(p, q) {{\n  {body}\n  return p;\n}}\nfetch(url("/api/a", window.q));\n'
    scan = scan_tree({"app/use.js": source}, JS_FRONTEND)
    assert not scan.calls
    [problem] = scan.kinds("unresolved_frontend_path")
    assert "(url_assigned): fetch(url(" in problem.message
    assert "written at frontend/app/use.js:2)" in problem.message


# The assignment may be read and only its test undecided, so the message claims no value is unreadable.
@pytest.mark.parametrize("body", ['if (window.x) p = "/api" + p;', 'p = "/other";'])
def test_an_assigned_url_is_not_said_to_be_unreadable(scan_tree: Callable[..., Scan], body: str) -> None:
    source = f'function u(p) {{\n  {body}\n  return p;\n}}\nfetch(u("/b"));\n'
    [problem] = scan_tree({"app/use.js": source}, JS_FRONTEND).kinds("unresolved_frontend_path")
    assert "assigns again, so what it starts with is not known" in problem.message


# Each URL helper and the URLs its calls send.
URL_HELPERS = {
    (
        'function u(p, id) {\n  if (id) { p += "/" + id; return p; }\n  return p;\n}\nfetch(u("/b", 7));\n'
        'fetch(u("/c"));\n'
    ): [
        "/b/7",
        "/c",
    ],
    'function u(p, id) {\n  if (!id) { return p; }\n  return p + "/" + id;\n}\nfetch(u("/b", 7));\nfetch(u("/c"));\n': [
        "/b/7",
        "/c",
    ],
    # An argument that is `undefined`, however it gets there, takes the default, so the early return stays.
    (
        'function u(p, v = "v1") {\n  if (v) return p + "/a";\n  return p;\n}\nconst api = (p, v) => u(p, v);\n'
        'fetch(api("/b"));\n'
    ): ["/b/a"],
    'function u(p, v = 1) {\n  if (v) return p + "/a";\n  return p;\n}\nfetch(u("/b", undefined));\n': ["/b/a"],
    (
        'function u(p, v = 1) {\n  if (v) return p + "/a";\n  return p;\n}\nconst api = (p, o) => u(p, o.v);\n'
        'fetch(api("/b", { x: 1 }));\n'
    ): ["/b/a"],
    (
        'function u(p, { v = 1 } = {}) {\n  if (v) return p + "/a";\n  return p;\n}\n'
        'const api = (p, v) => u(p, { v });\nfetch(api("/b"));\n'
    ): ["/b/a"],
    'function u(p, { v = 1 } = {}) {\n  if (v) return p + "/a";\n  return p;\n}\nfetch(u("/b", { v: undefined }));\n': [
        "/b/a"
    ],
    'function u(p, v = 0) {\n  if (v) return p + "/a";\n  return p;\n}\nfetch(u("/b", undefined));\n': ["/b"],
    'function u(p, v = 1) {\n  if (v) return p + "/a";\n  return p;\n}\nfetch(u("/b", null));\n': ["/b"],
    (
        'function u(p) {\n  p += (p.includes("?") ? "&" : "?") + "a=1";\n'
        '  p += (p.includes("?") ? "&" : "?") + "b=2";\n  return p;\n}\n'
        'fetch(u("/b"));\n'
    ): ["/b?a=1&b=2"],
}


@pytest.mark.parametrize("source", URL_HELPERS)
def test_a_url_helper_gives_no_url_it_cannot_send(scan_tree: Callable[..., Scan], source: str) -> None:
    scan = scan_tree({"app/use.js": source}, JS_FRONTEND)
    assert [render(u) for c in scan.calls for u in c["urls"]] == URL_HELPERS[source]
    assert not scan.problems


def test_a_client_that_adds_a_query_to_its_url_makes_its_own_request(scan_tree: Callable[..., Scan]) -> None:
    body = '  if (init?.params) url += "?" + new URLSearchParams(init.params);\n  return fetch(url, init);'
    tree = {
        "lib/requestJson.js": _client_of(body),
        "app/use.js": 'const { requestJson } = require("../lib/requestJson.js");\nrequestJson("/api/a");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, _call_client("requestJson"))))
    assert not scan.problems
    assert [(c["file"], c["line"]) for c in scan.calls] == [("frontend/app/use.js", 2)]


_HTTP = 'import { http } from "../lib/http.js";\n'
_CJS = 'const { requestJson } = require("../lib/requestJson.js");\n'
_LOADED = 'const o = require("../lib/api.js");\no.f("/api/x");\n'


def _exporting(body: str, use: str = _LOADED) -> dict[str, str]:
    return {"lib/api.js": _CJS + body, "app/use.js": use}


# A client that the program changes, or may not export: the diagnostic at the call says what the program does, and
# where. (what the call reads, the tree, why, the line it names)
CHANGED_CLIENTS = {
    "member": (
        {"app/use.js": _HTTP + 'http.get = fake;\nhttp.get("/api/x");\n'},
        "the program writes it elsewhere",
        "`http.get`, written at frontend/app/use.js:2",
    ),
    "binding": (
        {
            "app/use.js": (
                'let { requestJson } = require("../lib/requestJson.js");\nrequestJson = fake;\nrequestJson("/x");\n'
            )
        },
        "the program writes it elsewhere",
        "`requestJson = fake`, written at frontend/app/use.js:2",
    ),
    "holder": (
        {"app/use.js": 'let c = require("../lib/requestJson.js");\nc = fake;\nc.requestJson("/x");\n'},
        "the program writes it elsewhere",
        "`c = fake`, written at frontend/app/use.js:2",
    ),
    "set-to-void": (
        _exporting("exports.f = requestJson;\nexports.f = void 0;\n"),
        "the program writes it elsewhere",
        "`exports.f = void 0`, written at frontend/lib/api.js:3",
    ),
    "written-twice-taken-apart": (
        _exporting(
            "exports.f = requestJson;\nexports.f = () => {};\n", 'const { f } = require("../lib/api.js");\nf("/x");\n'
        ),
        "the program writes it elsewhere",
        "`exports.f = () => {}`, written at frontend/lib/api.js:3",
    ),
    "under-a-condition": (
        _exporting("if (window.on) exports.f = requestJson;\n"),
        "loading its file may not run the export",
        "`exports.f = requestJson`, exported at frontend/lib/api.js:2",
    ),
    "above-its-export": (
        {"app/use.js": _CJS + 'exports.f("/x");\nexports.f = requestJson;\n'},
        "it is read before the line that exports it runs",
        "`exports.f = requestJson`, exported at frontend/app/use.js:3",
    ),
    "by-another-file": (
        _exporting("exports.f = requestJson;\n", 'require("../lib/api.js").f = fake;\n' + _LOADED),
        "the program writes it elsewhere",
        '`require("../lib/api.js").f`, written at frontend/app/use.js:1',
    ),
}


@pytest.mark.parametrize(("tree", "cause", "where"), CHANGED_CLIENTS.values(), ids=CHANGED_CLIENTS)
def test_a_changed_client_says_what_changes_it(
    scan_tree: Callable[..., Scan], tree: dict[str, str], cause: str, where: str
) -> None:
    tree = {
        "lib/requestJson.js": _client_of("  return fetch(url, init);"),
        "lib/http.js": "export const http = { get: (url) => fetch(url) };\n",
    } | tree
    http = ClientSpec(kind="instance", module="frontend/lib/http.js", export="http", base_path="")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, _call_client("requestJson"), http)))
    assert not scan.calls
    [message] = [p.message for p in scan.problems if p.message.endswith(('("/x")', '("/api/x")'))]
    assert f"{cause}, so whether it is an API client is unknown ({where}) (client_not_resolved)" in message


_VERB = 'const o = { m: "PUT" };\n'
# A method read from a member that is written. (the file after the object, the write it names, the line it is on)
WRITTEN_METHODS = {
    "member": ('o.m = "POST";\nfetch("/api/x", { method: o.m });\n', "o.m", 2),
    "shorthand": ('o.m = "POST";\nconst { m: method } = o;\nfetch("/api/x", { method });\n', "o.m", 2),
    "const": ('o.m = "POST";\nconst verb = o.m;\nfetch("/api/x", { method: verb });\n', "o.m", 2),
    "template": ('o.m = "PA";\nfetch("/api/x", { method: `${o.m}TCH` });\n', "o.m", 2),
    "branch": ('o.m = "POST";\nfetch("/api/x", { method: window.on ? "PUT" : o.m });\n', "o.m", 2),
}


@pytest.mark.parametrize(("rest", "member", "line"), WRITTEN_METHODS.values(), ids=WRITTEN_METHODS)
def test_a_written_method_names_the_write(scan_tree: Callable[..., Scan], rest: str, member: str, line: int) -> None:
    scan = scan_tree({"app/use.js": _VERB + rest}, JS_FRONTEND)
    assert [c["method"] for c in scan.calls] == ["UNKNOWN"]
    [limitation] = scan.kinds("unresolved_http_method")
    assert f"writes elsewhere: `{member}`, written at frontend/app/use.js:{line})" in limitation.message


def _handed_on(name: str, value: str, times: int = 12) -> str:
    """``const {name}0 = {value};`` and ``times`` constants that only hand it on."""
    chain = [f"const {name}{n} = {name}{n - 1};" for n in range(1, times + 1)]
    return "\n".join([f"const {name}0 = {value};", *chain])


# However often a value is handed on, it is the same value: (the file, its last line's method and URLs).
LONG_CHAINS = {
    "a-write": (
        f'const o = {{ method: "GET" }};\n{_handed_on("x", "o")}\nx12.method = "PUT";\nfetch("/a", o);\n',
        ["UNKNOWN"],
        ["/a"],
    ),
    "a-client": (f'{_HTTP}{_handed_on("c", "http")}\nc12.get("/a");\n', ["GET"], ["/a"]),
    "a-module-member": (
        f'const m = require("../lib/requestJson.js");\n{_handed_on("r", "m.requestJson")}\nr12("/a");\n',
        ["GET"],
        ["/a"],
    ),
    "a-url-object": (f'const e = {{ a: "/a" }};\n{_handed_on("g", "e", 40)}\nfetch(g40.a);\n', ["GET"], ["/a"]),
    "a-deep-member": (
        (
            'const o = { a: { b: { c: { d: { e: { f: { g: { h: { i: { method: "GET" } } } } } } } } } };\n'
            'o.a.b.c.d.e.f.g.h.i.method = "PUT";\nfetch("/a", o.a.b.c.d.e.f.g.h.i);\n'
        ),
        ["UNKNOWN"],
        ["/a"],
    ),
}


@pytest.mark.parametrize(("source", "methods", "urls"), LONG_CHAINS.values(), ids=LONG_CHAINS)
def test_a_long_chain_of_names_is_followed_to_its_end(
    scan_tree: Callable[..., Scan], source: str, methods: list[str], urls: list[str]
) -> None:
    tree = {
        "lib/requestJson.js": _client_of("  return fetch(url, init);"),
        "lib/http.js": "export const http = {};\n",
        "app/use.js": source,
    }
    http = ClientSpec(kind="instance", module="frontend/lib/http.js", export="http", base_path="")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, _call_client("requestJson"), http)))
    line = source.count("\n")
    assert [c["method"] for c in scan.at("app/use.js", line)] == methods
    assert scan.paths("app/use.js", line) == urls


# One line reads a client several times. (the file, the line)
REPEATED_READS = {
    "bound-to-itself": ('import { http } from "../lib/http.js";\nhttp.get = http.get.bind(http);\n', 2),
    "listed": ('import { http } from "../lib/http.js";\nexport const all = [http.get, http.get, http.get];\n', 2),
    "default-and-named": (
        'import { http } from "../lib/http.js";\nexport default { http: http.get, default: http.get };\n',
        2,
    ),
}


@pytest.mark.parametrize(("source", "line"), REPEATED_READS.values(), ids=REPEATED_READS)
def test_one_place_is_reported_once(scan_tree: Callable[..., Scan], source: str, line: int) -> None:
    http = ClientSpec(kind="instance", module="frontend/lib/http.js", export="http", base_path="")
    scan = scan_tree(
        {"lib/http.js": "export const http = {};\n", "app/use.js": source}, replace(JS_FRONTEND, clients=(http,))
    )
    found = [(p.line, p.message) for p in scan.problems]
    assert len(found) == len(set(found))
    assert [n for n, _ in found] == [line]


# How a file may spell `exports` and `module` where it exports a client.
SPELLED_EXPORTS = {
    "plain": "exports.f = requestJson;",
    # A file is read for exports only where its text holds the word, so each of these says it in a comment.
    "escaped-first": r"\u0065xports.f = requestJson; // exports",
    "escaped-last": r"export\u0073.f = requestJson; // exports",
    "escaped-module": r"m\u006Fdule.export\u0073 = { f: requestJson }; // exports",
    "after-a-comment": "/* the client */ exports/* here */.f = requestJson;",
}


@pytest.mark.parametrize("written", SPELLED_EXPORTS.values(), ids=SPELLED_EXPORTS)
def test_an_export_is_read_however_its_name_is_spelled(scan_tree: Callable[..., Scan], written: str) -> None:
    tree = {"lib/requestJson.js": _client_of("  return fetch(url, init);")} | _exporting(written + "\n")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, _call_client("requestJson"))))
    assert _calls_of(scan, "requestJson") == [("GET", "/api/x")]


_CONFIG = 'export const E = { url: "/api/a" };\n'
_PATCH = "export function patch(o) {\n  o.url = window.url;\n}\n"
_PATCH_USE = 'import { patch } from "../lib/patch.js";\n'
# The ways another file comes to name an object and hand it to the function that writes it.
HANDED_ACROSS_FILES = {
    "import": {"app/use.js": _PATCH_USE + 'import { E } from "../lib/config.js";\npatch(E);\nfetch(E.url);\n'},
    "namespace": {"app/use.js": _PATCH_USE + 'import * as c from "../lib/config.js";\npatch(c.E);\nfetch(c.E.url);\n'},
    "re-export": {
        "lib/barrel.js": 'export * from "./config.js";\n',
        "app/use.js": _PATCH_USE + 'import { E } from "../lib/barrel.js";\npatch(E);\nfetch(E.url);\n',
    },
    "renamed": {
        "app/use.js": _PATCH_USE + 'import { E as other } from "../lib/config.js";\npatch(other);\nfetch(other.url);\n'
    },
    "dynamic-import": {
        "app/use.js": _PATCH_USE + 'const { E } = await import("../lib/config.js");\npatch(E);\nfetch(E.url);\n'
    },
    "require": {"app/use.js": _PATCH_USE + 'const { E } = require("../lib/config.js");\npatch(E);\nfetch(E.url);\n'},
    "held-by-another-module": {
        "lib/box.js": 'import { E } from "./config.js";\nexport const box = { held: E };\n',
        "app/use.js": _PATCH_USE + 'import { box } from "../lib/box.js";\npatch(box.held);\nfetch(box.held.url);\n',
    },
}


@pytest.mark.parametrize("files", HANDED_ACROSS_FILES.values(), ids=HANDED_ACROSS_FILES)
def test_a_function_handed_an_object_writes_it_whichever_file_names_it(
    scan_tree: Callable[..., Scan], files: dict[str, str]
) -> None:
    scan = scan_tree({"lib/config.js": _CONFIG, "lib/patch.js": _PATCH, **files}, JS_FRONTEND)
    assert not scan.calls
    [problem] = [p for p in scan.problems if p.file == "frontend/app/use.js"]
    assert "written at frontend/lib/patch.js:2" in problem.message


_AXIOS = 'import axios from "axios";\n'
# Writes of `get` on what the package gives, or on a namesake of it.
PACKAGE_WRITES = {
    "same-file": ({"app/use.js": _AXIOS + "axios.get = window.send;\n"}, False),
    "another-file": ({"lib/patch.js": 'import http from "axios";\nhttp.get = window.send;\n'}, False),
    "require": ({"lib/patch.js": 'const http = require("axios");\nhttp.get = window.send;\n'}, False),
    "handed": (
        {"lib/patch.js": _AXIOS + "function patch(o) {\n  o.get = window.send;\n}\npatch(axios);\n"},
        False,
    ),
    "unreadable-key": ({"lib/patch.js": _AXIOS + "axios[window.key] = window.send;\n"}, True),
    "constant-key": ({"lib/patch.js": _AXIOS + 'const M = "get";\naxios[M] = window.send;\n'}, False),
    "listed-keys": (
        {"lib/patch.js": _AXIOS + 'for (const m of ["get", "post"]) {\n  axios[m] = window.send;\n}\n'},
        False,
    ),
    "keys-of-each": (
        {"lib/patch.js": _AXIOS + '["get"].forEach((m) => {\n  axios[m] = window.send;\n});\n'},
        False,
    ),
    "another-constant-key": ({"lib/patch.js": _AXIOS + 'const M = "post";\naxios[M] = window.send;\n'}, True),
    "other-listed-keys": (
        {"lib/patch.js": _AXIOS + 'for (const m of ["post", "put"]) {\n  axios[m] = window.send;\n}\n'},
        True,
    ),
    "a-property-of-it": ({"lib/patch.js": _AXIOS + "axios.defaults.timeout = 1;\n"}, True),
    "another-package": ({"lib/patch.js": 'import other from "other";\nother.get = window.send;\n'}, True),
}
# The declarations an installed package may have: the program does not read them as its own.
AXIOS_TYPES = {
    "node_modules/axios/package.json": '{"name": "axios", "types": "index.d.ts"}\n',
    "node_modules/axios/index.d.ts": "declare const axios: { get(url: string): Promise<any>; defaults: any };\n"
    "export default axios;\n",
}


@pytest.mark.parametrize("types", [{}, AXIOS_TYPES], ids=["untyped", "typed"])
@pytest.mark.parametrize(("files", "kept"), PACKAGE_WRITES.values(), ids=PACKAGE_WRITES)
def test_a_write_to_what_a_package_gives_counts_for_every_import_of_it(
    scan_tree: Callable[..., Scan], files: dict[str, str], kept: bool, types: dict[str, str]
) -> None:
    use = files.get("app/use.js", _AXIOS) + 'axios.get("/api/a");\n'
    tree = {
        ".gitignore": "node_modules/\n",
        "package.json": '{"dependencies": {"axios": "1.0.0", "other": "1.0.0"}}',
        **types,
        **files,
        "app/use.js": use,
    }
    axios = ClientSpec(kind="instance", package="axios", export="default", base_path="")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, axios)))
    assert _methods_by_path(scan) == ({"/api/a": "GET"} if kept else {})


def test_a_client_that_keeps_the_method_it_is_given_keeps_its_callers_rows(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "lib/put.js": 'export function put(url, init) {\n  init.method = "PUT";\n  return fetch(url, init);\n}\n',
        "lib/up.js": "export function up(url, init) {\n  init.method = init.method.toUpperCase();\n"
        "  return fetch(url, init);\n}\n",
        "app/other.js": 'import { up } from "../lib/up.js";\nup("/api/c", { method: "delete" });\n',
        "app/use.js": 'import { put } from "../lib/put.js";\nput("/api/a", { headers: {} });\n'
        'put("/api/b", { method: "DELETE" });\n',
    }
    put = ClientSpec(
        kind="call", module="frontend/lib/put.js", export="put", url_arg=0, init_arg=1, default_method="PUT"
    )
    up = ClientSpec(kind="call", module="frontend/lib/up.js", export="up", url_arg=0, init_arg=1)
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, put, up)))
    assert _methods_by_path(scan) == {"/api/a": "PUT", "/api/b": "UNKNOWN", "/api/c": "DELETE"}


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            'function api(path) {\n  return fetch(path, { credentials: "include" });\n}',
            "function api(path) {\n  return fetch(path);\n}",
        ),
        (
            "async function api(path) {\n  return await fetch(path);\n}",
            "function api(path) {\n  return fetch(path);\n}",
        ),
        (
            'var api = (path) => fetch(path, { credentials: "include" });',
            "function api(path) {\n  return fetch(path);\n}",
        ),
    ],
    ids=["functions", "an-async-function", "a-var-and-a-function"],
)
def test_a_client_that_global_scripts_each_declare_keeps_every_call(
    scan_tree: Callable[..., Scan], first: str, second: str
) -> None:
    tree = {"app.js": f'{first}\napi("/api/a");\n', "security.js": f'{second}\napi("/api/b");\n'}
    client = ClientSpec(kind="call", module="frontend/app.js", export="api", url_arg=0, init_arg=1)
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(client,)))
    assert sorted("".join(p.get("text", "") for p in url["parts"]) for c in scan.calls for url in c["urls"]) == [
        "/api/a",
        "/api/b",
    ]


_PACKAGE = 'import axios from "axios";\n'
# What holds the package instance, by every name it can be given: the files, and the one that requests.
PACKAGE_NAMES = {
    "the-import": {"app/use.js": _PACKAGE + 'axios.get("/api/a");\n'},
    "another-local-name": {"app/use.js": 'import http from "axios";\nhttp.get("/api/a");\n'},
    "the-default-by-name": {"app/use.js": 'import { default as http } from "axios";\nhttp.get("/api/a");\n'},
    "required": {"app/use.js": 'const http = require("axios");\nhttp.get("/api/a");\n'},
    "required-in-a-function": {
        "app/use.js": 'export function f() {\n  const http = require("axios");\n  return http.get("/api/a");\n}\n'
    },
    "required-by-its-default": {"app/use.js": 'const { default: http } = require("axios");\nhttp.get("/api/a");\n'},
    "handed-on-twice": {"app/use.js": _PACKAGE + 'const a = axios;\nconst b = a;\nb.get("/api/a");\n'},
    "handed-on-and-exported": {
        "lib/http.js": _PACKAGE + "export const http = axios;\n",
        "app/use.js": 'import { http } from "../lib/http.js";\nhttp.get("/api/a");\n',
    },
    "exported-under-another-name": {
        "lib/http.js": _PACKAGE + "const http = axios;\nexport { http as api };\n",
        "app/use.js": 'import { api as server } from "../lib/http.js";\nserver.get("/api/a");\n',
    },
    "re-exported": {
        "lib/http.js": _PACKAGE + "export const http = axios;\n",
        "lib/index.js": 'export { http as api } from "./http.js";\n',
        "app/use.js": 'import { api } from "../lib/index.js";\napi.get("/api/a");\n',
    },
    "a-commonjs-export": {
        "lib/http.js": 'const axios = require("axios");\nconst http = axios;\nexports.api = http;\n',
        "app/use.js": 'import { api } from "../lib/http.js";\napi.get("/api/a");\n',
    },
}


@pytest.mark.parametrize("files", PACKAGE_NAMES.values(), ids=PACKAGE_NAMES)
def test_a_package_instance_is_read_under_every_name_it_is_given(
    scan_tree: Callable[..., Scan], files: dict[str, str]
) -> None:
    tree = {"package.json": '{"dependencies": {"axios": "1.0.0"}}', **files}
    axios = ClientSpec(kind="instance", package="axios", export="default", base_path="")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(axios,)))
    assert _methods_by_path(scan) == {"/api/a": "GET"}


def _values_of_each_other(first: str) -> str:
    """20 names, each a choice between two readings of the one before, the first as `first` writes it."""
    chain = "".join(f"const x{i} = c ? x{i - 1} : x{i - 1};\n" for i in range(1, 21))
    return f"const q = {{ method: 'GET' }};\nfetch('/q', q);\nlet x0 = {first};\n{chain}x20.method = 'PUT';\n"


def _members_of_members(n: int) -> str:
    """Each of `n` objects holds, in either of two literals, the member of the one before."""
    chain = "".join(f"const y{i} = c ? {{ k: y{i - 1}.k }} : {{ k: y{i - 1}.k }};\n" for i in range(1, n + 1))
    written = f"y{n}.k.method = 'PUT';\nconst q = {{ method: 'GET' }};\nfetch('/q', q);\n"
    return f"const y0 = c ? {{ k: {{}} }} : {{ k: {{}} }};\n{chain}{written}"


def _written_under_keys_of(other: Callable[[int, int], str]) -> str:
    """Six objects, each with two writes under a key that `other` names the holder of."""
    names = "".join(f"const q{i} = {{ k: 'a' }};\n" for i in range(6))
    writes = "".join(f"q{i}[{other(i, step)}.k] = 1;\n" for i in range(6) for step in (1, 2))
    return f"const z = {{ k: 'a' }};\n{names}{writes}fetch('/q', q0);\n"


def _url_added_to(what: str) -> str:
    """A URL helper that appends `what` 18 times, and its call."""
    writes = f"  url += `&k=${{{what}}}`;\n" * 18
    return f"function build(url, id) {{\n{writes}  return url;\n}}\nfetch(build('/p', 1));\nfetch('/q');\n"


def _ring(give: str) -> str:
    """400 names, each a choice between `give` and an object of its own, each written."""
    values = "".join(f"var x{i} = c ? {give.format((i + 1) % 400)} : {{ u: {i} }};\n" for i in range(400))
    writes = "".join(f"x{i}.method = 'PUT';\n" for i in range(400))
    return f"const q = {{ method: 'GET' }};\n{values}{writes}fetch('/q', q);\n"


def _replaced(write: str, read: str) -> str:
    """A member given another value 1,500 times over, and a request that spreads `read`."""
    writes = "".join(f"o.{write.format(i)};\n" for i in range(1500))
    return f"const o = {{ init: {{}}, a: {{ init: {{}} }} }};\nconst p = {{}};\n{writes}fetch('/q', {{ ...{read} }});\n"


def _copied_onto_itself(source: str) -> str:
    """Nine members of one object, each an object, and each of them or `source` copied onto it."""
    members = "".join(f"m{i}: {{ init: {{}} }}, " for i in range(9))
    copies = "".join(f"Object.assign(o, {source}.m{i});\n" for i in range(9))
    return f"const o = {{ {members}}};\nconst p = {{ {members}}};\n{copies}fetch('/q', {{ ...o.m0 }});\n"


def _spread_often(read: str) -> str:
    """A member given another value 1,500 times over, and as many requests that spread `read`."""
    writes = "".join(f"o.init = {{ k{i}: 1 }};\n" for i in range(1500))
    requests = f"fetch('/q', {{ ...{read} }});\n" * 1500
    return f"const o = {{ init: {{}} }};\nconst p = {{ init: {{}} }};\n{writes}{requests}"


def _handed_often(handed: str) -> str:
    """`handed` given to 3,000 functions, and as many requests that spread a member of `ctx`, which one other function
    writes on another object.
    """
    functions = "".join(f"function s{i}(c) {{ return c; }}\ns{i}({handed});\n" for i in range(3000))
    requests = "fetch('/q', { ...ctx.options });\n" * 3000
    head = "const ctx = { options: {} };\nconst other = { options: {} };\n"
    return f"{head}function set(c) {{ c.options.method = 'PUT'; }}\nset(other);\n{functions}{requests}"


# Source that once took time growing faster than itself, and source of the same size that did not.
GROWING = {
    "an-object-handed-to-many-functions": (_handed_often("ctx"), _handed_often("other")),
    "a-member-replaced-and-spread-by-many-requests": (_spread_often("o.init"), _spread_often("p.init")),
    "members-copied-onto-their-own-object": (_copied_onto_itself("o"), _copied_onto_itself("p")),
    "a-member-spread-into-itself": (
        _replaced("init = {{ ...o.init, k{}: 1 }}", "o.init"),
        _replaced("init = {{ ...p.init, k{}: 1 }}", "o.init"),
    ),
    "a-member-given-itself": (
        _replaced("init = o.init || {{ k{}: 1 }}", "o.init"),
        _replaced("init = {{ k{}: 1 }}", "o.init"),
    ),
    "an-object-of-the-member-spread-into-itself": (
        _replaced("a = {{ ...o.a, k{}: 1 }}", "o.a.init"),
        _replaced("a = {{ ...p, k{}: 1 }}", "o.a.init"),
    ),
    "a-ring-of-values": (_ring("x{}"), _ring("y")),
    "a-value-that-refers-to-itself": (
        _values_of_each_other("c ? x0 : { method: 'GET' }"),
        _values_of_each_other("c ? y : { method: 'GET' }"),
    ),
    "members-reached-along-two-ways": (_members_of_members(24), _members_of_members(2)),
    "keys-read-through-each-other": (
        _written_under_keys_of(lambda i, step: f"q{(i + step) % 6}"),
        _written_under_keys_of(lambda i, step: "z"),
    ),
    "a-url-added-to-itself": (_url_added_to("url"), _url_added_to("id")),
}


@pytest.mark.scaling
@pytest.mark.parametrize(("hard", "easy"), GROWING.values(), ids=GROWING)
def test_following_a_value_costs_what_the_program_does(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, hard: str, easy: str
) -> None:
    def written(name: str, source: str) -> Path:
        write_tree(tmp_path / name, {"app.js": source})
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, JS_FRONTEND, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert not [p for p in result.problems if p.kind == "analysis_failed"]
        assert "/q" in [render(url) for call in result.calls for url in call["urls"]]

    assert_child_costs_like(written("hard", hard), written("easy", easy), scan, max_ratio=3.0)


@pytest.mark.scaling
@pytest.mark.parametrize(
    "statement", ["if (P.z{i}) P.m{i} = 1;", "if (P.z{i}) return; P.m{i} = 1;"], ids=["writes", "guards-and-writes"]
)
def test_writes_in_one_block_cost_what_the_block_does(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, statement: str
) -> None:
    def written(name: str, size: int) -> Path:
        lines = [statement.format(i=i) for i in range(10000)]
        blocks = "".join("{\n" + "\n".join(lines[i : i + size]) + "\n}\n" for i in range(0, len(lines), size))
        write_tree(tmp_path / name, {"app.js": f"(function () {{\n{blocks}}})();\nfetch('/q');\n"})
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, JS_FRONTEND, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert [render(url) for call in result.calls for url in call["urls"]] == ["/q"]
        assert not result.problems

    # The same statements, in one block and in blocks of 100.
    assert_child_costs_like(written("hard", 10000), written("easy", 100), scan, max_ratio=3.0)


# A link of a chain: what `x{n}` is given of the variable before it, `x{m}`. Each names it twice.
CHOICE_LINKS = {
    "conditional": "const x{n} = c ? x{m} : (d ? x{m} : y);",
    "or-and-nullish": "const x{n} = x{m} || (x{m} ?? y);",
    "members": "const x{n} = {{ url: '/c', a: c ? x{m}.a : (d ? x{m}.a : y) }};",
    "in-a-circle": "var x{n} = c ? x{m} : (d ? x{m} : y);",
}


@pytest.mark.parametrize("links", [1, 3, 40])
@pytest.mark.parametrize("form", CHOICE_LINKS)
def test_each_choice_of_a_chain_is_read_once(scan_tree: Callable[..., Scan], form: str, links: int) -> None:
    member = ".a" if form == "members" else ""
    # A circle: the first value may be the last.
    start = {
        "members": "const x0 = { a: { url: '/a' } };",
        "in-a-circle": f"var x0 = c ? x{links} : {{ url: '/a' }};",
    }.get(form, "const x0 = { url: '/a' };")
    lines = [start, "const y = { url: '/b' };"]
    lines += [CHOICE_LINKS[form].format(n=n, m=n - 1) for n in range(1, links + 1)]
    source = "const c = Math.random(), d = 0;\n" + "\n".join(lines) + f"\nfetch(x{links}{member}.url);\n"
    scan = scan_tree({"app.js": source}, JS_FRONTEND)
    assert [render(url) for call in scan.calls for url in call["urls"]] == ["/a", "/b"]
    assert not {p.kind for p in scan.problems} & {"analysis_failed", "url_variants_truncated"}


def _follows_its_link(levels: int) -> str:
    """A name that takes, of what it holds, the link to the next of `levels` nested objects, with a write on it."""
    nested = "{}"
    for _ in range(levels):
        nested = f"{{ n: {nested} }}"
    return f"const q = {{ method: 'GET' }};\nvar o = c ? o.n : {nested};\no.method = 'PUT';\nfetch('/q', q);\n"


@pytest.mark.parametrize(("levels", "method"), [(60, "GET"), (200, "UNKNOWN")], ids=["read", "too-deep"])
def test_a_circle_that_is_not_read_to_the_end_states_no_method(
    scan_tree: Callable[..., Scan], levels: int, method: str
) -> None:
    scan = scan_tree({"app.js": _follows_its_link(levels)}, JS_FRONTEND)
    assert [call["method"] for call in scan.calls] == [method]
    assert [p.kind for p in scan.problems if p.kind == "analysis_failed"] == []


# What a URL helper adds to the URL it is given, and whether the URL it returns is read.
ADDED = {
    "itself-a-few-times": ('  url += "&k=" + url;\n' * 3, True),
    "itself-in-a-template": ("  url += `&k=${url}`;\n" * 3, True),
    "itself-over-and-over": ('  url += "&k=" + url;\n' * 40, False),
    "itself-in-a-template-over-and-over": ("  url += `&k=${url}`;\n" * 40, False),
    "itself-inside-a-call-over-and-over": ('  url += "&k=" + String(url);\n' * 40, True),
    "another-value": ('  url += "&k=" + id;\n' * 40, True),
    "a-query-built-elsewhere": ("  let q = '';\n" + '  q += "&a=1";\n' * 100 + '  url += "?x=1" + q;\n', True),
}


@pytest.mark.parametrize(("body", "read"), ADDED.values(), ids=ADDED)
def test_a_url_that_keeps_adding_itself_is_not_read(scan_tree: Callable[..., Scan], body: str, read: bool) -> None:
    source = f"function build(url, id) {{\n{body}  return url;\n}}\nfetch(build('/p', 1));\n"
    scan = scan_tree({"app.js": source}, JS_FRONTEND)
    rows = [render(url) for call in scan.calls for url in call["urls"]]
    assert [row.startswith("/p") for row in rows] == ([True] if read else [])
    assert [p.kind for p in scan.problems if p.is_diagnostic] == ([] if read else ["unresolved_frontend_path"])


# A client, `value` of the variable before, whose init reaches its request through `levels` variables, each declared
# and then assigned `writes` times more.
def _assigned_along(levels: int, writes: int, value: str, start: str, request: str) -> dict[str, str]:
    body, before = "", start
    for i in range(1, levels + 1):
        given = value.format(before)
        body += f"  let v{i} = {given};\n" + f"  if (url) v{i} = {given};\n" * writes
        before = f"v{i}"
    client = f"export function api(url, init) {{\n{body}  return fetch(url, {request.format(before)});\n}}\n"
    calls = "import { api } from './lib/api.js';\napi('/p', { method: 'PUT' });\napi('/q');\n"
    return js_tree(**{"lib/api.js": client, "app.js": calls})


API_JS_SPEC = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
API_JS_FRONTEND = replace(JS_FRONTEND, clients=(FETCH_SPEC, API_JS_SPEC))

# What each variable is given of the one before, the first one's start, what the request is made with, and the rows
# where every path to the request is read.
ASSIGNED_INITS = {
    "the-init": ("{}", "init", "{}", ["PUT /p", "GET /q"]),
    "a-copy-of-the-init": ("{{ ...{} }}", "init", "{}", ["PUT /p", "GET /q"]),
    "an-init-of-the-client's": ("{}", "{ method: 'GET' }", "{}", ["UNKNOWN /p", "GET /q"]),
    "a-method-name": ("{}", "'GET'", "{{ ...init, method: {} }}", ["UNKNOWN /p", "GET /q"]),
}


@pytest.mark.parametrize(("value", "start", "request_", "rows"), ASSIGNED_INITS.values(), ids=ASSIGNED_INITS)
@pytest.mark.parametrize(("levels", "writes"), [(2, 2), (3, 5), (3, 14)], ids=["2x2", "3x5", "3x14"])
def test_an_init_assigned_along_many_paths_is_read(
    scan_tree: Callable[..., Scan], value: str, start: str, request_: str, rows: list[str], levels: int, writes: int
) -> None:
    scan = scan_tree(_assigned_along(levels, writes, value, start, request_), API_JS_FRONTEND)
    assert [f"{call['method']} {render(url)}" for call in scan.calls for url in call["urls"]] == rows


def _assigned_in_a_circle(names: str, writes: int) -> dict[str, str]:
    """A client whose variables each take a copy of every other, `writes` times."""
    body = "".join(f"  let {name} = init;\n" for name in names)
    body += "".join(f"  if (url) {a} = {{ ...{b} }};\n" * writes for a in names for b in names if a != b)
    client = f"export function api(url, init) {{\n{body}  return fetch(url, {names[-1]});\n}}\n"
    calls = "import { api } from './lib/api.js';\napi('/p', { method: 'PUT' });\napi('/q');\n"
    return js_tree(**{"lib/api.js": client, "app.js": calls})


# Inits that cannot be read once for each variable: variables that take each other, and methods handed on through many
# variables, whose number multiplies.
TOO_MANY_PATHS = {
    "variables-in-a-circle": _assigned_in_a_circle("abcd", 16),
    "an-init-of-the-client's": _assigned_along(6, 16, "{}", "{ method: 'GET' }", "{}"),
    "a-method-name": _assigned_along(6, 16, "{}", "'GET'", "{{ ...init, method: {} }}"),
}


@pytest.mark.parametrize("tree", TOO_MANY_PATHS.values(), ids=TOO_MANY_PATHS)
def test_an_init_read_along_too_many_paths_gives_no_method(
    scan_tree: Callable[..., Scan], tree: dict[str, str]
) -> None:
    scan = scan_tree(tree, API_JS_FRONTEND)
    assert [f"{call['method']} {render(url)}" for call in scan.calls for url in call["urls"]] == [
        "UNKNOWN /p",
        "UNKNOWN /q",
    ]
    assert not [p for p in scan.problems if p.kind == "analysis_failed"]


def _wrapped(times: int, value: str, step: str) -> str:
    for _ in range(times):
        value = step.format(value)
    return value


_COPIES = "  const copy = (o) => ({ ...o });\n  const del = (o) => ({ ...o, method: 'DELETE' });\n"
_DELETED = "{ ...init, method: 'DELETE' }"

# A client's body, which puts `DELETE` `n` steps below the init it requests with.
CHANGED_UNDER_COPIES = {
    "helper-calls": lambda n: f"{_COPIES}  return fetch(url, {_wrapped(n, 'del(init)', 'copy({})')});\n",
    "helper-variables": lambda n: (
        f"{_COPIES}  const v0 = del(init);\n"
        + "".join(f"  const v{i} = copy(v{i - 1});\n" for i in range(1, n + 1))
        + f"  return fetch(url, v{n});\n"
    ),
    "choices": lambda n: f"  return fetch(url, {_wrapped(n, _DELETED, '(url ? {} : {{}})')});\n",
    "a-variable-assigned-choices": lambda n: (
        f"  let o = init;\n  o = {_wrapped(n, _DELETED, '(url ? {} : init)')};\n  return fetch(url, o);\n"
    ),
    "an-init-of-its-own": lambda n: (
        f"  return fetch(url, {_wrapped(n, "{ method: 'DELETE' }", '(url ? {} : {{}})')});\n"
    ),
    "spreads": lambda n: f"  return fetch(url, {_wrapped(n, _DELETED, '{{ ...{} }}')});\n",
    "object-assign": lambda n: f"  return fetch(url, {_wrapped(n, _DELETED, 'Object.assign({{}}, {})')});\n",
}


# 70 is past the bound on copies.
@pytest.mark.parametrize("steps", [2, 30, 70])
@pytest.mark.parametrize("body", CHANGED_UNDER_COPIES.values(), ids=CHANGED_UNDER_COPIES)
def test_a_method_changed_under_many_copies_is_not_the_callers(
    scan_tree: Callable[..., Scan], body: Callable[[int], str], steps: int
) -> None:
    client = f"export function api(url, init) {{\n{body(steps)}}}\n"
    calls = "import { api } from './lib/api.js';\napi('/p', { method: 'PUT' });\napi('/q');\n"
    scan = scan_tree(js_tree(**{"lib/api.js": client, "app.js": calls}), API_JS_FRONTEND)
    rows = {render(url): call["method"] for call in scan.calls for url in call["urls"]}
    assert rows["/p"] == "UNKNOWN"
    assert ("frontend/app.js", 2) in [(p.file, p.line) for p in scan.kinds("unresolved_http_method")]


def _linked(name: str, count: int, first: str, step: str) -> str:
    """`{name}0` given `first`, and each of the next `count` variables the one before as `step` writes it."""
    return f"  const {name}0 = {first};\n" + "".join(
        f"  const {name}{i} = {step.format(f'{name}{i - 1}')};\n" for i in range(1, count + 1)
    )


def _copied(count: int, step: str = "{{ ...{} }}") -> str:
    """A body that requests with the last of `count` variables, each a copy of the one before and the first of the
    init.
    """
    return _linked("v", count - 1, step.format("init"), step) + f"  return fetch(url, v{count - 1});\n"


def _passed(value: str) -> str:
    return f"  return fetch(url, {value});\n"


def _on_two_chains(shared: int, on_top: int, first: str, second: str) -> str:
    """A body that spreads the end of one chain of copies and the end of a chain that goes on from it."""
    return (
        _linked("s", shared, "{ ...init }", "{{ ...{} }}")
        + _linked("t", on_top, f"{{ ...s{shared} }}", "{{ ...{} }}")
        + _passed(f"{{ ...{first}, ...{second} }}")
    )


def _presets(count: int, second: int, first: str) -> str:
    """`count` variables after `d0`, which is `first`, each spreading the one before and the one `second` before it."""
    lines = f"  const d0 = {first};\n"
    for i in range(1, count + 1):
        spreads = ", ".join(f"...d{i - back}" for back in sorted({1, min(second, i)}))
        lines += f"  const d{i} = {{ {spreads} }};\n"
    return lines


_PRESETS = (
    "  const base = { cache: 'no-store' };\n"
    "  const json = { ...base, headers: {} };\n"
    "  const authed = { ...json };\n"
    "  const sent = { ...authed };\n"
    "  const traced = { ...sent };\n"
)
_SPREAD = "{{ ...{} }}"
_ASSIGN = "Object.assign({{}}, {})"

# A client's body that passes its caller's method on.
PASSED_ON = {
    "four-unrelated-presets": _PRESETS + _passed("{ ...traced, ...init }"),
    "names": _linked("v", 200, "init", "{}") + _passed("v200"),
    "names-assigned-again": "".join(f"  let v{i};\n  v{i} = {f'v{i - 1}' if i else 'init'};\n" for i in range(60))
    + _passed("v59"),
    "spreads-to-the-bound": _passed(_wrapped(64, "init", _SPREAD)),
    "spread-variables": _copied(60),
    "object-assigns": _passed(_wrapped(64, "init", _ASSIGN)),
    "object-assign-variables": _copied(60, _ASSIGN),
    "helper-calls": "  const copy = (o) => ({ ...o });\n" + _passed(_wrapped(60, "init", "copy({})")),
    "choices": _passed(_wrapped(60, "init", "(url ? {} : init)")),
    "two-chains-within-the-bound": _on_two_chains(20, 20, "s20", "t20"),
    "a-fan": _presets(60, 2, "{ ...init }") + _passed("d60"),
}
# The same past the bound on copies, which is counted along the longest way whichever of the two is spread first.
PAST_THE_BOUND = {
    "spreads": _passed(_wrapped(65, "init", _SPREAD)),
    "spread-variables": _copied(70),
    "object-assigns": _passed(_wrapped(65, "init", _ASSIGN)),
    "object-assign-variables": _copied(70, _ASSIGN),
    "two-chains-short-first": _on_two_chains(40, 30, "s40", "t30"),
    "two-chains-long-first": _on_two_chains(40, 30, "t30", "s40"),
}
CALLERS_ROWS = ["PUT /p", "GET /q"]
NOT_READ_ROWS = ["UNKNOWN /p", "UNKNOWN /q"]


def _client_of_kind(kind: str, body: str) -> tuple[dict[str, str], FrontendConfig]:
    """A client of `kind` with `body`, and a call of it that names `PUT` and one that names no method."""
    spec = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    client = f"export function api(url, init) {{\n{body}}}\n"
    calls = "import { api } from './lib/api.js';\napi('/p', { method: 'PUT' });\napi('/q');\n"
    if kind == "method":
        spec = replace(spec, kind="method", export="Api", member="request")
        client = f"export class Api {{\n  request(url, init) {{\n{body}  }}\n}}\n"
        calls = (
            "import { Api } from './lib/api.js';\nconst api = new Api();\n"
            "api.request('/p', { method: 'PUT' });\napi.request('/q');\n"
        )
    elif kind == "options":
        spec = ClientSpec(
            kind="options",
            module="frontend/lib/api.js",
            export="api",
            options_arg=0,
            url_property="url",
            method_property="method",
        )
        client = f"export function api(init) {{\n  const url = init.url;\n{body}}}\n"
        calls = "import { api } from './lib/api.js';\napi({ url: '/p', method: 'PUT' });\napi({ url: '/q' });\n"
    return js_tree(**{"lib/api.js": client, "app.js": calls}), replace(JS_FRONTEND, clients=(FETCH_SPEC, spec))


def _assert_method_rows(scan: Scan, rows: list[str]) -> None:
    assert [f"{call['method']} {render(url)}" for call in scan.calls for url in call["urls"]] == rows
    assert bool(scan.kinds("unresolved_http_method")) is (rows == NOT_READ_ROWS)


@pytest.mark.parametrize(
    ("body", "rows"),
    [(body, CALLERS_ROWS) for body in PASSED_ON.values()] + [(body, NOT_READ_ROWS) for body in PAST_THE_BOUND.values()],
    ids=[*PASSED_ON, *(f"past-the-bound-{name}" for name in PAST_THE_BOUND)],
)
def test_a_method_passed_on_is_the_callers_up_to_the_bound(
    scan_tree: Callable[..., Scan], body: str, rows: list[str]
) -> None:
    _assert_method_rows(scan_tree(*_client_of_kind("call", body)), rows)


@pytest.mark.parametrize(
    "write",
    ["", "el.json = ['a'];", "Object.assign(el, { json: 'a' });", "el.json = {};"],
    ids=["no-write", "a-list", "a-text-assigned-on", "an-object"],
)
def test_a_client_helper_is_followed_past_a_write_that_gives_no_function(
    scan_tree: Callable[..., Scan], write: str
) -> None:
    body = "    return fetch(url, this.json(init));\n  }\n  json(b) {\n    return { method: 'POST', body: b };\n"
    files, config = _client_of_kind("method", body)
    files["other.js"] = f"export const f = (el) => {{ {write} }};\n"
    _assert_method_rows(scan_tree(files, config), NOT_READ_ROWS)


KIND_BODIES = {
    "four-unrelated-presets": (PASSED_ON["four-unrelated-presets"], CALLERS_ROWS),
    "object-assign-variables": (_copied(30, _ASSIGN), CALLERS_ROWS),
    "changed-under-copies": (
        _linked("v", 30, _DELETED, _SPREAD) + _passed("v30"),
        NOT_READ_ROWS,
    ),
    "past-the-bound": (PAST_THE_BOUND["spread-variables"], NOT_READ_ROWS),
}


@pytest.mark.parametrize("kind", ["method", "options"])
@pytest.mark.parametrize(("body", "rows"), KIND_BODIES.values(), ids=KIND_BODIES)
def test_the_bound_on_copies_holds_for_every_kind_of_client(
    scan_tree: Callable[..., Scan], kind: str, body: str, rows: list[str]
) -> None:
    _assert_method_rows(scan_tree(*_client_of_kind(kind, body)), rows)


# The presets (`count` after the first, each naming the one `second` before it as well as the one before), the value the
# request is made with, and the method of the call that names `PUT`.
COPY_SHAPES = {
    "a-chain-of-the-init": (60, 1, "{ ...init }", "d60", "PUT"),
    "a-fan-of-the-init": (60, 2, "{ ...init }", "d60", "PUT"),
    "a-fan-of-presets": (60, 2, "{ a: 1 }", "{ ...d60, ...init }", "PUT"),
    "a-chain-far-past-the-bound": (2000, 1, "{ ...init }", "d2000", "UNKNOWN"),
}


@pytest.mark.scaling
@pytest.mark.parametrize(("count", "second", "first", "passed", "method"), COPY_SHAPES.values(), ids=COPY_SHAPES)
def test_following_copies_costs_what_the_client_does(
    typescript_toolchain: ts_bridge.Toolchain,
    tmp_path: Path,
    count: int,
    second: int,
    first: str,
    passed: str,
    method: str,
) -> None:
    def written(name: str, declarations: str, value: str, expected: str) -> tuple[Path, str]:
        tree, _ = _client_of_kind("call", declarations + _passed(value))
        write_tree(tmp_path / name, tree)
        return tmp_path / name, expected

    def scan(case: tuple[Path, str]) -> None:
        repo, expected = case
        result = route_map.scan_frontend(repo, API_JS_FRONTEND, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert not [p for p in result.problems if p.kind == "analysis_failed"]
        rows = {render(url): call["method"] for call in result.calls for url in call["urls"]}
        assert rows["/p"] == expected

    # As many declarations, none of which names another.
    flat = "".join(f"  const d{i} = {{ ...init }};\n" for i in range(count + 1))
    hard = written("hard", _presets(count, second, first), passed, method)
    assert_child_costs_like(hard, written("easy", flat, f"d{count}", "PUT"), scan, max_ratio=3.0)


# What a client gives a variable that it tests for what it holds, which asks whether the variable is the init.
TESTS_WHAT_IT_GIVES = {
    "a-body-made-again": "opts.json ? { ...opts, body: JSON.stringify(opts.json) } : opts",
    "the-init-again": "opts.x ? { ...init, a: 1 } : init",
    "the-variable-again": "opts && opts.x ? { ...opts, a: 1 } : opts",
}


@pytest.mark.parametrize("given", TESTS_WHAT_IT_GIVES.values(), ids=TESTS_WHAT_IT_GIVES)
def test_a_client_that_tests_the_variable_it_assigns_is_read(
    scan_tree: Callable[..., Scan], monkeypatch: pytest.MonkeyPatch, given: str
) -> None:
    neutral = ts_bridge.neutral_environment
    monkeypatch.setattr(
        ts_bridge, "neutral_environment", lambda: {**neutral(), "NODE_OPTIONS": "--max-old-space-size=512"}
    )
    client = (
        f"export function api(url, init) {{\n  let opts = init;\n  opts = {given};\n  return fetch(url, opts);\n}}\n"
    )
    calls = "import { api } from './lib/api.js';\napi('/p', { method: 'PUT' });\napi('/q');\n"
    scan = scan_tree(js_tree(**{"lib/api.js": client, "app.js": calls}), API_JS_FRONTEND)
    assert [f"{call['method']} {render(url)}" for call in scan.calls for url in call["urls"]] == ["PUT /p", "GET /q"]


@pytest.mark.scaling
@pytest.mark.parametrize("value", ["{}", "{{ ...{} }}"], ids=["the-init", "a-copy-of-the-init"])
def test_following_an_init_costs_what_the_client_does(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path, value: str
) -> None:
    def written(name: str, given: str) -> Path:
        write_tree(tmp_path / name, _assigned_along(5, 16, given, "init", "{}"))
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, API_JS_FRONTEND, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert not [p for p in result.problems if p.kind == "analysis_failed"]
        assert "/q" in [render(url) for call in result.calls for url in call["urls"]]

    # The easy client gives every variable the init itself, so there is one path to each.
    assert_child_costs_like(written("hard", value), written("easy", value.replace("{}", "init")), scan, max_ratio=3.0)


def _chain_to_fetch(order: range) -> str:
    """4000 names, each a copy of the next and the last `fetch`, declared in `order`."""
    lines = "".join(f"const a{i} = {'fetch' if i == 3999 else f'a{i + 1}'};\n" for i in order)
    return f"{lines}fetch('/q');\n"


@pytest.mark.scaling
def test_finding_the_names_of_fetch_costs_what_the_program_does(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    def written(name: str, order: range) -> Path:
        write_tree(tmp_path / name, {"app.js": _chain_to_fetch(order)})
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, JS_FRONTEND, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert "/q" in [render(url) for call in result.calls for url in call["urls"]]

    # Declared from the last one on, each name is known when the next is read.
    hard, easy = written("hard", range(4000)), written("easy", range(3999, -1, -1))
    assert_child_costs_like(hard, easy, scan, max_ratio=3.0)


def _minified(holder: str) -> str:
    """As a minifier writes a bundle: 3000 functions that name their own variables with the same letters and copy them
    into one another, and one more whose `holder` is `fetch`.
    """
    body = "var n=e,r=n,t=r;e();n();r();t();"
    functions = "".join(f"function f{i}(e){{{body}}}\n" for i in range(3000))
    return f"{functions}function g(){{const {holder}=window.fetch;{holder}('/q')}}\n"


@pytest.mark.scaling
def test_a_letter_that_holds_fetch_in_one_scope_costs_nothing_in_the_others(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    def written(name: str, holder: str) -> Path:
        write_tree(tmp_path / name, {"app.js": _minified(holder)})
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, JS_FRONTEND, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert [render(url) for call in result.calls for url in call["urls"]] == ["/q"]
        assert not result.problems

    # `e` is also the letter every other function uses; `send` is no other variable's.
    assert_child_costs_like(written("hard", "e"), written("easy", "send"), scan, max_ratio=1.5)


def _replaced_bundle(helper: str) -> str:
    """A bundle that replaces `fetch` through a `helper`, among 3000 functions that copy their own one-letter variables
    into one another.
    """
    body = "var n=e,r=n,t=r;" + "[e,n,r,t];" * 10
    functions = "".join(f"function f{i}(e){{{body}}}\n" for i in range(3000))
    patch = (
        f"const raw=window.fetch;function {helper}(u){{return raw(u)}}window.fetch=function(u){{return {helper}(u)}};"
    )
    return f"{functions}{patch}\n"


@pytest.mark.scaling
def test_a_helper_named_like_a_bundles_variables_costs_nothing_in_them(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    def written(name: str, helper: str) -> Path:
        write_tree(tmp_path / name, {"app.js": _replaced_bundle(helper)})
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, JS_FRONTEND, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert not result.calls
        assert not result.problems

    assert_child_costs_like(written("hard", "e"), written("easy", "send"), scan, max_ratio=1.5)


def _entries_bundle(member: str, size: int) -> str:
    """An object of ``size`` members, the first an object and each other ``member``, as many writes on an entry picked
    by a key, and a request that spreads the first member.
    """
    members = ", ".join(f"k{i}: {member if i else '{}'}" for i in range(size))
    writes = "".join(f"export function w{i}(n) {{ table[n].method = 'PUT'; }}\n" for i in range(size))
    return f"const table = {{ {members} }};\n{writes}export const get = () => fetch('/a', {{ ...table.k0 }});\n"


@pytest.mark.scaling
def test_writes_on_entries_picked_by_a_key_cost_what_the_program_does(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    def written(name: str, member: str) -> Path:
        write_tree(tmp_path / name, {"app.js": _entries_bundle(member, 6000)})
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, JS_FRONTEND, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert [call["method"] for call in result.calls] == ["UNKNOWN"]

    # Each write may be on any member, and is filed once for all of them, not once for each.
    assert_child_costs_like(written("hard", "{}"), written("easy", "0"), scan, max_ratio=1.8)


def _picking_chain(source: str, size: int) -> str:
    """``size`` variables that each pick an entry of the ``source`` of them, and a write on each."""
    picks = "".join(f"  const p{i} = {source.format(i - 1)}[n];\n  p{i}.method = 'PUT';\n" for i in range(1, size))
    return (
        "const table = { a: {} };\nexport function arm(n) {\n  const p0 = table[n];\n"
        f"{picks}}}\nexport const get = () => fetch('/a', {{ ...table.a }});\n"
    )


@pytest.mark.scaling
def test_entries_picked_from_entries_are_each_read_once(
    typescript_toolchain: ts_bridge.Toolchain, tmp_path: Path
) -> None:
    def written(name: str, source: str) -> Path:
        write_tree(tmp_path / name, {"app.js": _picking_chain(source, 600)})
        return tmp_path / name

    def scan(repo: Path) -> None:
        result = route_map.scan_frontend(repo, JS_FRONTEND, typescript_toolchain)
        assert isinstance(result, route_map.FrontendScan), result
        assert [call["method"] for call in result.calls] == ["GET"]

    # What each name may be is kept, so a chain of them costs what as many picks from the first do.
    assert_child_costs_like(written("hard", "p{}"), written("easy", "p0"), scan, max_ratio=5)


@pytest.mark.parametrize(
    ("member", "spread", "method"),
    [
        ("#defaults = { credentials: 'include' };", "this.#defaults", "GET"),
        ("@tune() #defaults = { credentials: 'include' };", "this.#defaults", "UNKNOWN"),
        ("private defaults = { credentials: 'include' };", "this.defaults", "UNKNOWN"),
        ("private readonly defaults: RequestInit = { credentials: 'include' };", "this.defaults", "UNKNOWN"),
        ("#config = { init: { credentials: 'include' } };", "this.#config.init", "GET"),
        ("#config: { init: RequestInit }; constructor() { this.#config = { init: {} }; }", "this.#config.init", "GET"),
        ("#config = { a: { init: {} } };", "this.#config.a.init", "GET"),
        ("config = { init: { credentials: 'include' } };", "this.config.init", "UNKNOWN"),
        ("private config = { init: { credentials: 'include' } };", "this.config.init", "UNKNOWN"),
        ("#config = { init: {}, ...rest };", "this.#config.init", "UNKNOWN"),
        ("#config = { init: DEFAULTS };", "this.#config.init", "UNKNOWN"),
        ("#config = { init: {} }; copy() { return { ...this.#config }; }", "this.#config.init", "UNKNOWN"),
        ("#config = { init: {}, fix() {} }; run() { this.#config.fix(); }", "this.#config.init", "UNKNOWN"),
    ],
    ids=[
        "private-name",
        "decorated",
        "private-modifier",
        "private-readonly-typed",
        "private-member",
        "private-member-of-a-constructor",
        "private-member-further-in",
        "plain-member",
        "private-modifier-member",
        "a-spread-in-the-literal",
        "a-member-that-is-not-written-out",
        "the-field-copied",
        "a-method-of-the-field-called",
    ],
)
def test_only_a_private_name_keeps_a_classs_defaults_from_other_code(
    scan_tree: Callable[..., Scan], member: str, spread: str, method: str
) -> None:
    # Node runs no decorator, so the runtime tables of the held matrix cannot.
    source = (
        "declare function tune(): any;\nexport class Api {\n"
        f"  {member}\n  get() {{ return fetch('/a', {{ ...{spread} }}); }}\n}}\n"
    )
    scan = scan_tree({"api.ts": source}, JS_FRONTEND)
    assert isinstance(scan.result, route_map.FrontendScan)
    assert [call["method"] for call in scan.result.calls] == [method]


# Declarations that make `send` the built-in `fetch`, and one that only takes what a call of it gives.
NAMES_OF_FETCH = {
    "the-name": ("const send = fetch;", True),
    "a-member-of-the-global": ("const send = window.fetch;", True),
    "a-keyed-member-of-the-global": ("const send = globalThis['fetch'];", True),
    "bound": ("const send = window.fetch.bind(window);", True),
    "bound-twice": ("const send = fetch.bind(null).bind(null);", True),
    "in-parentheses": ("const send = (fetch);", True),
    "a-copy-declared-later": ("const send = first;\nconst first = window.fetch;", True),
    "taken-from-the-global": ("const { fetch: send } = window;", True),
    "what-a-call-gives": ("const send = await fetch('/q');", False),
}


@pytest.mark.parametrize(("declared", "held"), NAMES_OF_FETCH.values(), ids=NAMES_OF_FETCH)
def test_a_call_of_a_name_that_holds_fetch_is_a_request(
    scan_tree: Callable[..., Scan], declared: str, held: bool
) -> None:
    scan = scan_tree({"app.js": f"{declared}\nsend('/x');\n"}, JS_FRONTEND)
    rows = [render(url) for call in scan.calls for url in call["urls"]]
    assert ("/x" in rows) is held


_AXIOS = 'import axios from "axios";\n'
_KY = 'import ky from "ky";\n'
# What gives an `instance` client that takes `(url, config)`: a package's instance, or one made from it. (export, files)
PACKAGE_MADE = {
    "axios.create": ("api", {"lib/http.js": _AXIOS + "export const api = axios.create({ timeout: 1 });\n"}),
    "ky.create": ("api", {"lib/http.js": _KY + "export const api = ky.create({});\n"}),
    "ky.extend": ("api", {"lib/http.js": _KY + "const base = ky.create({});\nexport const api = base.extend({});\n"}),
    "the-package-itself": ("api", {"lib/http.js": _AXIOS + "export const api = axios;\n"}),
    "default-export": ("default", {"lib/http.js": _AXIOS + "export default axios.create();\n"}),
    "default-export-of-a-const": (
        "default",
        {"lib/http.js": _AXIOS + "const c = axios.create();\nexport default c;\n"},
    ),
    "exported-later": ("api", {"lib/http.js": _AXIOS + "const api = axios.create();\nexport { api };\n"}),
    "from-another-file": (
        "api",
        {
            "lib/base.js": _KY + "export const base = ky.create({});\n",
            "lib/http.js": 'import { base } from "./base.js";\nexport const api = base.extend({});\n',
        },
    ),
    "commonjs": (
        "api",
        {"lib/http.js": 'const axios = require("axios");\nconst api = axios.create();\nmodule.exports = { api };\n'},
    ),
    "exports-member": ("api", {"lib/http.js": 'exports.api = require("axios").create();\n'}),
    "required-default": ("api", {"lib/http.js": 'exports.api = require("axios").default.create();\n'}),
    "required-default-held": (
        "api",
        {"lib/http.js": 'const axios = require("axios").default;\nexport const api = axios.create();\n'},
    ),
    "namespace": ("api", {"lib/http.js": 'import * as axios from "axios";\nexport const api = axios.create();\n'}),
    "namespace-default": (
        "api",
        {"lib/http.js": 'import * as ky from "ky";\nexport const api = ky.default.extend({});\n'},
    ),
}


def _instance_scan(scan_tree: Callable[..., Scan], export: str, files: dict[str, str], use: str) -> Scan:
    load = "api" if export == "default" else f"{{ {export} as api }}"
    tree = files | {"app/use.js": f'import {load} from "../lib/http.js";\n{use}'}
    spec = ClientSpec(kind="instance", module="frontend/lib/http.js", export=export, base_path="")
    return scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, spec)))


@pytest.mark.parametrize(("export", "files"), PACKAGE_MADE.values(), ids=PACKAGE_MADE)
def test_an_instance_a_package_makes_takes_the_url_first(
    scan_tree: Callable[..., Scan], export: str, files: dict[str, str]
) -> None:
    scan = _instance_scan(scan_tree, export, files, 'api("/c", { method: "post" });\napi.request("/d", {});\n')
    rows = [(c["method"], render(c["urls"][0])) for c in scan.calls if c["file"] == "frontend/app/use.js"]
    assert rows == [("POST", "/c"), ("GET", "/d")], scan.problems


_POSTS = 'fetch(url, { method: "POST", body: data })'
# An instance the program writes itself, or may: what its second argument means is its own.
OWN_INSTANCES = {
    "object": f"export const api = {{\n  get: (url) => fetch(url),\n  request: (url, data) => {_POSTS},\n}};\n",
    "init-over": 'export const api = { request: (url, init) => fetch(url, { ...init, method: "POST" }) };\n',
    "chosen-method": (
        'export const api = {\n  request(url, { json, method = json ? "POST" : "GET" } = {}) {\n'
        "    return fetch(url, { method });\n  },\n};\n"
    ),
    "class": f"class Api {{\n  request(url, data) {{\n    return {_POSTS};\n  }}\n}}\nexport const api = new Api();\n",
    "function": f"export function api(url, data) {{\n  return {_POSTS};\n}}\n",
    "arrow": f"export const api = (url, data) => {_POSTS};\n",
    "handed-to-a-call": _AXIOS + "const wrap = (c) => c;\nexport const api = wrap(axios.create());\n",
    "create-of-its-own": "const own = { create: () => (url, data) => url };\nexport const api = own.create();\n",
    "let": _AXIOS + "export let api = axios.create();\n",
    "another-package": 'import redaxios from "redaxios";\nexport const api = redaxios.create();\n',
}


@pytest.mark.parametrize("module", OWN_INSTANCES.values(), ids=OWN_INSTANCES)
def test_an_instance_of_the_program_is_not_read_as_url_and_config(scan_tree: Callable[..., Scan], module: str) -> None:
    use = 'api.request("/c", { name: "x" });\napi("/d", { name: "y" });\n'
    scan = _instance_scan(scan_tree, "api", {"lib/http.js": module}, use)
    assert not [c for c in scan.calls if c["file"] == "frontend/app/use.js"]
    said = [(p.line, "options_not_object" in p.message) for p in scan.problems if p.file == "frontend/app/use.js"]
    assert said == [(2, True), (3, True)], scan.problems


_GET = "(u) => fetch(u)"
_POST = '(u, b) => fetch(u, { method: "POST", body: b })'
_BOTH = f"api.get = {_GET};\napi.post = {_POST};\n"
_LOOP = "api[m] = (u) => fetch(u, { method: m.toUpperCase() });"
# Members the object is made without and the program writes in one place: that write defines them.
ASSIGNED_MEMBERS = {
    "object": f"export const api = {{}};\n{_BOTH}",
    "beside-a-declared-member": f'export const api = {{ base: "/x" }};\n{_BOTH}',
    "function": f"export function api() {{}}\n{_BOTH}",
    "arrow": f"export const api = () => {{}};\n{_BOTH}",
    "commonjs": f"const api = {{}};\n{_BOTH}module.exports = {{ api }};\n",
    "exports-member": "exports.api = {};\n" + _BOTH.replace("api.", "exports.api."),
    "list": f'export const api = {{}};\n["get", "post"].forEach((m) => {{\n  {_LOOP}\n}});\n',
    "for-of": f'export const api = {{}};\nfor (const m of ["get", "post"]) {_LOOP}\n',
    "object-assign": f"export const api = {{}};\nObject.assign(api, {{ get: {_GET}, post: {_POST} }});\n",
    # The member holds what that write gives or nothing, and a call of nothing requests nothing.
    "under-a-condition": f"export const api = {{}};\nif (window.on) {{\n{_BOTH}}}\n",
    "in-a-function": f"export const api = {{}};\nexport function install() {{\n{_BOTH}}}\n",
}


@pytest.mark.parametrize("module", ASSIGNED_MEMBERS.values(), ids=ASSIGNED_MEMBERS)
def test_a_member_one_write_gives_an_instance_is_not_rewritten(scan_tree: Callable[..., Scan], module: str) -> None:
    scan = _instance_scan(scan_tree, "api", {"lib/http.js": module}, 'api.get("/a");\napi.post("/b", {});\n')
    rows = [(c["method"], render(c["urls"][0])) for c in scan.calls if c["file"] == "frontend/app/use.js"]
    assert rows == [("GET", "/a"), ("POST", "/b")], scan.problems
    assert not [p for p in scan.problems if p.file == "frontend/app/use.js"]


def test_a_member_one_write_gives_a_required_instance_is_not_rewritten(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "lib/http.js": f"const api = {{}};\n{_BOTH}module.exports = api;\n",
        "app/use.js": 'const api = require("../lib/http.js");\napi.get("/a");\napi.post("/b", {});\n',
    }
    spec = ClientSpec(kind="instance", module="frontend/lib/http.js", export="api", base_path="")
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, spec)))
    rows = [(c["method"], render(c["urls"][0])) for c in scan.calls if c["file"] == "frontend/app/use.js"]
    assert rows == [("GET", "/a"), ("POST", "/b")], scan.problems


def test_a_member_one_write_gives_a_cast_instance_is_not_rewritten(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "tsconfig.json": TSCONFIG,
        "lib/http.ts": "type Api = { get(u: string): unknown };\nexport const api = {} as Api;\n"
        "api.get = (u: string) => fetch(u);\n",
        "app/use.ts": 'import { api } from "../lib/http";\napi.get("/a");\n',
    }
    spec = ClientSpec(kind="instance", module="frontend/lib/http.ts", export="api", base_path="")
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC, spec)))
    assert [(c["method"], render(c["urls"][0])) for c in scan.calls if c["file"] == "frontend/app/use.ts"] == [
        ("GET", "/a")
    ], scan.problems


_FAKE = "api.get = window.fake;\n"
# A second write, a write over a member the object is made with or may be, and a removal replace what a call reaches.
REWRITTEN_MEMBERS = {
    "written-twice": f"export const api = {{}};\napi.get = {_GET};\n{_FAKE}",
    "written-then-filled": f"export const api = {{}};\napi.get = {_GET};\napi.get ||= window.fake;\n",
    "a-loop-and-a-write": f'export const api = {{}};\nfor (const m of ["get"]) {_LOOP}\n{_FAKE}',
    "declared": f"export const api = {{ get: {_GET} }};\n{_FAKE}",
    "declared-getter": f"export const api = {{\n  get get() {{\n    return {_GET};\n  }},\n}};\n{_FAKE}",
    "spread": f"const base = {{ get: {_GET} }};\nexport const api = {{ ...base }};\n{_FAKE}",
    "computed": f"const key = window.key;\nexport const api = {{ [key]: {_GET} }};\n{_FAKE}",
    "prototype": f"const base = {{ get: {_GET} }};\nexport const api = {{ __proto__: base }};\n{_FAKE}",
    "package-instance": _AXIOS + f"export const api = axios.create();\n{_FAKE}",
    "package": _AXIOS + f"export const api = axios;\n{_FAKE}",
    "made-by-a-call": f"const make = () => window.client;\nexport const api = make();\n{_FAKE}",
    "class-instance": (
        f"class Api {{\n  get(u) {{\n    return fetch(u);\n  }}\n}}\nexport const api = new Api();\n{_FAKE}"
    ),
    "removed": "export const api = {};\ndelete api.get;\n",
}


@pytest.mark.parametrize("module", REWRITTEN_MEMBERS.values(), ids=REWRITTEN_MEMBERS)
def test_a_rewritten_member_of_an_instance_is_no_row(scan_tree: Callable[..., Scan], module: str) -> None:
    scan = _instance_scan(scan_tree, "api", {"lib/http.js": module}, 'api.get("/a");\n')
    assert not [c for c in scan.calls if c["file"] == "frontend/app/use.js"]
    said = [p.message for p in scan.problems if p.file == "frontend/app/use.js"]
    assert len(said) == 1, scan.problems
    assert "(client_not_resolved)" in said[0], scan.problems


# A request member taken apart from `require()` of a package instance, and what takes none. (use, how often it is said)
REQUIRED_MEMBERS = {
    'const { post } = require("axios");\npost("/x");': 1,
    'const { get: read, put } = require("axios");\nread("/x");': 1,
    'const { defaults, ...rest } = require("axios");\nrest.get("/x");': 1,
    'const { ["post"]: send } = require("axios");\nsend("/x");': 1,
    'const { AxiosError, isAxiosError, defaults } = require("axios");': 0,
    'const { post } = require("./own.js");\npost("/x");': 0,
}


@pytest.mark.parametrize(("use", "said"), REQUIRED_MEMBERS.items(), ids=range(len(REQUIRED_MEMBERS)))
def test_a_request_member_taken_from_a_required_instance_is_reported(
    scan_tree: Callable[..., Scan], use: str, said: int
) -> None:
    spec = ClientSpec(kind="instance", package="axios", export="default", base_path="")
    tree = {"app/own.js": "exports.post = (u) => u;\n", "app/use.js": use + "\n"}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, spec)))
    assert not scan.calls
    messages = [p.message for p in scan.problems]
    assert len(messages) == said, scan.problems
    assert all(f"({NOT_CALLED})" in m for m in messages), scan.problems


_IN_PLACE = "{ get(u) { return fetch(u); } }"
_REQUIRED = 'const m = require("../lib/api.js");\n'
# A request member taken apart from the client a module object holds: (module, use, how often it is said)
HELD_MEMBERS = {
    "of exports.default": (f"exports.default = {_IN_PLACE};\n", _REQUIRED + "const { get } = m.default;\n", 1),
    "of a literal's default": (
        f"module.exports = {{ default: {_IN_PLACE} }};\n",
        _REQUIRED + "const { get } = m.default;\n",
        1,
    ),
    "of a namespace's default": (
        f"export default {_IN_PLACE};\n",
        'import * as m from "../lib/api.js";\nconst { get } = m.default;\n',
        1,
    ),
    "by the rest": (f"export default {_IN_PLACE};\n", _REQUIRED + "let { ...held } = m.default;\n", 1),
    "another member, not as a const": (f"export default {_IN_PLACE};\n", _REQUIRED + "let { del } = m.default;\n", 1),
    "of a default it cannot prove": (
        f"exports.default = {_IN_PLACE};\n",
        'import * as m from "../lib/api.js";\nconst { get } = m.default;\n',
        1,
    ),
    "no request member": (f"export default {_IN_PLACE};\n", _REQUIRED + "const { defaults } = m.default;\n", 0),
}


def test_the_rest_of_a_member_under_a_function_clients_name_is_no_diagnostic(scan_tree: Callable[..., Scan]) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0)
    use = "async function f(body) {\n  const { a, ...rest } = (await body).api;\n  return rest;\n}\n"
    tree = {"lib/api.js": "export const api = (u) => fetch(u);\n", "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [p.message for p in scan.problems] == []


@pytest.mark.parametrize(("module", "use", "said"), HELD_MEMBERS.values(), ids=list(HELD_MEMBERS))
def test_a_request_member_taken_from_the_client_a_module_holds_is_reported(
    scan_tree: Callable[..., Scan], module: str, use: str, said: int
) -> None:
    spec = ClientSpec(kind="instance", module="frontend/lib/api.js", export="default", base_path="")
    scan = scan_tree({"lib/api.js": module, "app/use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, spec)))
    messages = [p.message for p in scan.problems if p.file == "frontend/app/use.js"]
    assert len(messages) == said, scan.problems
    assert all(f"({NOT_CALLED})" in m or "could not resolve callee default" in m for m in messages), scan.problems


_SEND = "export const api = (u) => fetch(u);\n"
_BARREL = 'export { api } from "./api.js";\n'
_API = _shape_client("call", "lib/api.js", "api", url_arg=0)
_INDEX = replace(_API, module="frontend/lib/index.js")
_OTHER = replace(_API, module="frontend/lib/other.js")
_TWO_NAMES = "const send = (u) => fetch(u);\nexport { send as zed, send as api };\n"
_ZED = replace(_API, export="zed", base_path="/zed")
_METHOD = _shape_client("method", "lib/api.js", "Api", member="request", url_arg=0)
_AXIOS_PACKAGE = ClientSpec(kind="instance", package="axios", export="default", base_path="/a")
_GLOBAL = ClientSpec(kind="global", name="send", url_arg=0)
# Entries that a config may list in either order: the files, the entries, the calls, and each call's client and URL.
ENTRIES: dict[str, tuple[dict[str, str], tuple[ClientSpec, ...], str, list[tuple[str, str]]]] = {
    "one function through its module and a barrel": (
        {"lib/api.js": _SEND, "lib/index.js": _BARREL},
        (_API, _INDEX),
        'import { api } from "./lib/index.js";\napi("/a");\n',
        [("api", "/a")],
    ),
    "a base_path on the second of them": (
        {"lib/api.js": _SEND, "lib/index.js": _BARREL},
        (_API, replace(_INDEX, base_path="/v1")),
        'import { api } from "./lib/index.js";\napi("/a");\n',
        [("api", "/v1/a")],
    ),
    "two functions": (
        {"lib/api.js": _SEND, "lib/other.js": _SEND},
        (_API, _OTHER),
        'import { api as a } from "./lib/api.js";\nimport { api as b } from "./lib/other.js";\na("/a");\nb("/b");\n',
        [("api (frontend/lib/api.js)", "/a"), ("api (frontend/lib/other.js)", "/b")],
    ),
    "two functions, one through a barrel too": (
        {"lib/api.js": _SEND, "lib/index.js": _BARREL, "lib/other.js": _SEND},
        (_API, _INDEX, _OTHER),
        'import { api as a } from "./lib/index.js";\nimport { api as b } from "./lib/other.js";\na("/a");\nb("/b");\n',
        [("api (frontend/lib/api.js)", "/a"), ("api (frontend/lib/other.js)", "/b")],
    ),
    "a module that does not declare one": (
        {"lib/api.js": _SEND, "lib/other.js": "export const b = 1;\n"},
        (_API, _OTHER),
        'import { api } from "./lib/api.js";\napi("/a");\n',
        [("api", "/a")],
    ),
    "two names for one function": (
        {"lib/api.js": _TWO_NAMES},
        (_ZED, replace(_API, base_path="/api")),
        'import { zed } from "./lib/api.js";\nzed("/a");\n',
        [("api", "/api/a")],
    ),
    "a method through a barrel": (
        {
            "lib/api.js": (
                "export class Api {\n  request(u) {\n    return fetch(u);\n  }\n}\nexport const api = new Api();\n"
            ),
            "lib/index.js": 'export { Api } from "./api.js";\n',
        },
        (_METHOD, replace(_METHOD, module="frontend/lib/index.js", base_path="/v1")),
        'import { api } from "./lib/api.js";\napi.request("/a");\n',
        [("Api.request", "/v1/a")],
    ),
    "a package written twice": (
        {"package.json": '{"dependencies":{"axios":"1"}}\n'},
        (replace(_AXIOS_PACKAGE, base_path="/z"), _AXIOS_PACKAGE),
        'import axios from "axios";\naxios.get("/x");\n',
        [("axios", "/a/x")],
    ),
    "a global written twice": (
        {},
        (replace(_GLOBAL, base_path="/z"), replace(_GLOBAL, base_path="/a")),
        'send("/x");\n',
        [("send", "/a/x")],
    ),
}


@pytest.mark.parametrize("name", ENTRIES)
def test_the_order_of_the_config_decides_nothing(scan_tree: Callable[..., Scan], name: str) -> None:
    files, clients, use, rows = ENTRIES[name]
    listed, turned = (
        scan_tree(files | {"use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, *clients[::order])))
        for order in (1, -1)
    )
    assert sorted((c["client"], render(c["urls"][0])) for c in listed.calls if c["file"] == "frontend/use.js") == rows
    assert turned.calls == listed.calls
    assert [p.message for p in turned.problems] == [p.message for p in listed.problems]


_PREFIXING = 'export const api = (u) => fetch("/v1" + u);\n'
_BY_OBJECT = "export const api = (o) => window.request(o);\n"
_OPTIONS = ClientSpec(kind="options", module="frontend/lib/api.js", export="api", options_arg=0, url_property="url")
_OPTIONS_INDEX = replace(_OPTIONS, module="frontend/lib/index.js")
# Two entries for one function, one of them alone setting an option, or both: the module, the entries, the call, and the
# method and URL it then has.
JOINED_ENTRIES = {
    "a base_path on the barrel": (_PREFIXING, (_API, replace(_INDEX, base_path="/v1")), 'api("/a")', ("GET", "/v1/a")),
    "a base_path on the module": (_PREFIXING, (replace(_API, base_path="/v1"), _INDEX), 'api("/a")', ("GET", "/v1/a")),
    "an empty base_path": (_PREFIXING, (_API, replace(_INDEX, base_path="")), 'api("/a")', ("GET", "/a")),
    "a different base_path on each": (
        _PREFIXING,
        (replace(_API, base_path="/m"), replace(_INDEX, base_path="/i")),
        'api("/a")',
        ("GET", "/m/a"),
    ),
    "a default_method": (
        'export const api = (u) => fetch(u, { method: "PUT" });\n',
        (_API, replace(_INDEX, default_method="PUT")),
        'api("/a")',
        ("PUT", "/a"),
    ),
    "a url_arg and an init_arg": (
        "export const api = (key, u, init) => fetch(u, init);\n",
        (_API, replace(_INDEX, url_arg=1, init_arg=2)),
        'api("k", "/a", { method: "PUT" })',
        ("PUT", "/a"),
    ),
    "a method_property": (
        _BY_OBJECT,
        (_OPTIONS, replace(_OPTIONS_INDEX, method_property="verb")),
        'api({ url: "/a", verb: "PUT" })',
        ("PUT", "/a"),
    ),
    "a url_property": (
        _BY_OBJECT,
        (_OPTIONS, replace(_OPTIONS_INDEX, url_property="path")),
        'api({ path: "/a" })',
        ("GET", "/a"),
    ),
}


@pytest.mark.parametrize("name", JOINED_ENTRIES)
def test_an_option_one_entry_sets_holds_for_the_function(scan_tree: Callable[..., Scan], name: str) -> None:
    module, clients, call, row = JOINED_ENTRIES[name]
    use = f'import {{ api }} from "./lib/index.js";\n{call};\n'
    tree = {"lib/api.js": module, "lib/index.js": _BARREL, "use.js": use}
    for order in (1, -1):
        scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, *clients[::order])))
        assert [(c["method"], render(c["urls"][0])) for c in scan.calls if c["file"] == "frontend/use.js"] == [row]
        said = [p.message for p in scan.problems if p.is_diagnostic]
        # `_PREFIXING` adds "/v1", which a `base_path` other than that does not name.
        assert all("(url_behind_path)" in message for message in said), said


@pytest.mark.parametrize("order", [1, -1], ids=["listed", "reversed"])
def test_a_same_origin_only_one_global_entry_sets_holds_for_the_global(
    scan_tree: Callable[..., Scan], order: int
) -> None:
    clients = (_GLOBAL, replace(_GLOBAL, same_origin_only=True))[::order]
    scan = scan_tree({"use.js": 'send("https://x.test/a");\nsend("/b");\n'}, replace(JS_FRONTEND, clients=clients))
    assert [render(c["urls"][0]) for c in scan.calls] == ["/b"]
    assert not scan.problems


def _with_overloads(head: str, body: str) -> str:
    return (
        f"{head}(url: string): Promise<Response>;\n{head}(url: string, init: RequestInit): Promise<Response>;\n"
        f"{head}(url: string, init?: RequestInit) {{ {body} }}\n"
    )


_PASSED_ON = "return fetch(url, init);"
# Where a wrapper or what it passes to is overloaded: the signatures say nothing of what runs.
OVERLOADED_WRAPPERS = {
    "exported": {"lib/api.ts": _with_overloads("export function api", _PASSED_ON)},
    "exported-by-name": {"lib/api.ts": _with_overloads("function api", _PASSED_ON) + "export { api };\n"},
    "re-exported": {
        "lib/api.ts": 'export * from "./impl";\n',
        "lib/impl.ts": _with_overloads("export function api", _PASSED_ON),
    },
    "through-an-overloaded-helper": {
        "lib/api.ts": (
            _with_overloads("function send", _PASSED_ON)
            + "export function api(url: string, init?: RequestInit) { return send(url, init); }\n"
        )
    },
    "through-an-overloaded-method": {
        "lib/api.ts": (
            f"class Sender {{\n{_with_overloads('send', _PASSED_ON)}}}\nconst sender = new Sender();\n"
            "export function api(url: string, init?: RequestInit) { return sender.send(url, init); }\n"
        )
    },
}


@pytest.mark.parametrize("files", OVERLOADED_WRAPPERS.values(), ids=OVERLOADED_WRAPPERS)
def test_an_overloaded_wrapper_is_read_by_its_implementation(
    scan_tree: Callable[..., Scan], files: dict[str, str]
) -> None:
    use = 'import { api } from "./lib/api";\napi("/a");\napi("/a", { method: "PUT" });\n'
    client = _shape_client("call", "lib/api.ts", "api", url_arg=0, init_arg=1)
    scan = scan_tree(files | {"use.ts": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    rows = [(c["method"], render(c["urls"][0])) for c in scan.calls if c["file"] == "frontend/use.ts"]
    assert rows == [("GET", "/a"), ("PUT", "/a")], scan.problems
    assert not [p for p in scan.problems if p.file == "frontend/use.ts"], scan.problems


def test_a_write_on_an_init_by_an_overloaded_function_is_seen(scan_tree: Callable[..., Scan]) -> None:
    source = (
        "function force(init: RequestInit): void;\n"
        'function force(init: any) {\n  init.method = "PUT";\n}\n'
        'export function go() {\n  const init = {};\n  force(init);\n  return fetch("/a", init);\n}\n'
    )
    scan = scan_tree({"use.ts": source}, replace(JS_FRONTEND, clients=(FETCH_SPEC,)))
    assert [(c["line"], c["method"]) for c in scan.calls] == [(8, "UNKNOWN")], scan.problems


def test_the_scan_reads_no_request_from_a_dot_directory(scan_tree: Callable[..., Scan]) -> None:
    call = 'import { apiFetch } from "@/lib/api";\nexport const run = () => apiFetch("/api/audit/runs");\n'
    tree = base_tree(BUILDERS_API, **{"lib/real.ts": call, ".agents/skills/demo/template.ts": call})
    scan = scan_tree(tree)
    files = {call["file"] for call in scan.calls}
    assert "frontend/lib/real.ts" in files
    assert not any("/." in file for file in files)


_ENV = "`${process.env.API_URL}/api${path}`"
_ENV_SENT = f"return fetch({_ENV}, init);"
_ENV_BASE = "const base = process.env.API_URL;\n"
# What stands before the client, and its body (with no body, the first is the whole module): every request of the
# client's URL is `fetch` of what its callers are listed with, behind a value of the environment at most, with the
# client's own init.
_OWN_REQUESTS = {
    "env-base": ("", _ENV_SENT),
    "const-with-nullish-fallback": (
        'const base = process.env.API_URL ?? "";\n',
        "return fetch(`${base}/api${path}`, init);",
    ),
    "const-with-or-fallback": (
        'const base = process.env.API_URL || "";\n',
        "return fetch(`${base}/api${path}`, init);",
    ),
    "vite-env": ("", "return fetch(`${import.meta.env.VITE_API}/api${path}`, init);"),
    "imported-base": ('import { base } from "./config";\n', "return fetch(`${base}/api${path}`, init);"),
    "sum": ("", 'return fetch(process.env.API_URL + "/api" + path, init);'),
    "constant-prefix": (_ENV_BASE + 'const API = "/api";\n', "return fetch(`${base}${API}${path}`, init);"),
    "base-and-prefix-in-one-const": (
        "const root = `${process.env.API_URL}/api`;\n",
        "return fetch(`${root}${path}`, init);",
    ),
    "query-after": ("", "return fetch(`${process.env.API_URL}/api${path}?v=1`, init);"),
    "url-in-a-const": ("", f"const url = {_ENV};\n  return fetch(url, init);"),
    "url-built-by-a-function": (
        "const url = (p: string) => `${process.env.API_URL}/api${p}`;\n",
        "return fetch(url(path), init);",
    ),
    "copy-of-the-init": (
        "",
        f'return fetch({_ENV}, {{ ...init, headers: {{ ...init?.headers, a: "1" }}, credentials: "include" }});',
    ),
    "init-with-an-empty-default": (
        f"export function apiFetch(path: string, init: RequestInit = {{}}) {{ {_ENV_SENT} }}\n",
        "",
    ),
    "no-init": (f"export function apiFetch(path: string) {{ return fetch({_ENV}); }}\n", ""),
    "reads-and-logs": ("", f"if (init?.signal?.aborted) console.log(path, init);\n  {_ENV_SENT}"),
    "in-a-closure": (
        "function retry(f: () => Promise<Response>) { return f().catch(f); }\n",
        f"return retry(() => fetch({_ENV}, init));",
    ),
    "two-requests": ("", f"return fetch({_ENV}, init).catch(() => fetch({_ENV}, init));"),
    "base-added-in-a-second-step": (
        "",
        "const url = `/api${path}`;\n  return fetch(`${process.env.API_URL}${url}`, init);",
    ),
    "base-added-by-a-helper": (
        "const withHost = (u: string) => `${process.env.API_URL}${u}`;\n",
        "return fetch(withHost(`/api${path}`), init);",
    ),
    "helper-that-only-logs": ("function note(u: string) { console.log(u); }\n", f"note(path);\n  {_ENV_SENT}"),
    "without-a-base-too": ("", f"if (init?.signal) return fetch(`/api${{path}}`, init);\n  {_ENV_SENT}"),
}
_OWN_REQUESTS_WHERE_MISSING = {
    "through-a-helper": (_PREFIX_WHERE_MISSING, "return fetch(`${base}${apiPath(path)}`, init);"),
    "ternary": (_ENV_BASE, 'return fetch(`${base}${path.startsWith("/api") ? path : `/api${path}`}`, init);'),
    "ternary-in-a-const": (
        _ENV_BASE + 'const API = "/api";\n',
        "const url = path.startsWith(API) ? path : API + path;\n  return fetch(`${base}${url}`, init);",
    ),
}


def _behind_base_scan(
    scan_tree: Callable[..., Scan], prelude: str, body: str, *clients: ClientSpec
) -> tuple[Scan, str]:
    api = f"{prelude}export function apiFetch(path: string, init?: RequestInit) {{\n  {body}\n}}\n" if body else prelude
    use = 'import { apiFetch } from "./api";\n' + "".join(
        f"export const c{i} = (id: string) => apiFetch(`{url}`);\n" for i, url in enumerate(_PASSED)
    )
    tree = {
        "tsconfig.json": TSCONFIG,
        "lib/api.ts": api,
        "lib/use.ts": use,
        "lib/config.ts": "export const base = process.env.API_URL;\n",
        "lib/a.ts": 'import { other } from "./b";\nexport const base = other ?? "";\n',
        "lib/b.ts": 'import { base } from "./a";\nexport const other = base ?? "";\n',
    }
    frontend = replace(FRONTEND, clients=(FETCH_SPEC, _prefix_client("apiFetch"), *clients))
    return scan_tree(tree, frontend), api


@pytest.mark.parametrize(
    ("prelude", "body", "listed"),
    [(*case, _ALWAYS) for case in _OWN_REQUESTS.values()]
    + [(*case, _ONCE) for case in _OWN_REQUESTS_WHERE_MISSING.values()],
    ids=[*_OWN_REQUESTS, *(f"where-missing-{name}" for name in _OWN_REQUESTS_WHERE_MISSING)],
)
def test_a_clients_own_request_behind_a_base_is_not_reported(
    scan_tree: Callable[..., Scan], prelude: str, body: str, listed: list[str]
) -> None:
    scan, _ = _behind_base_scan(scan_tree, prelude, body)
    assert [(c["file"], render(c["urls"][0])) for c in scan.calls] == [("frontend/lib/use.ts", url) for url in listed]
    assert not scan.kinds("unresolved_frontend_path")


_MARKED = f"/* sent */ {_ENV_SENT}"
_SEND_BARE = "function send(u: string, i?: RequestInit) { return fetch(`${process.env.API_URL}${u}`, i); }\n"
_FORCE = 'function force(i: any) { i.method = "PUT"; }\n'
_ENV_PATH_URL = "`${process.env.BASE_PATH}/api${path}`"
_URL = "const url = (p: string) => `${process.env.BASE_PATH}/api${p}`;\n"
_WITH_HOST = "const withHost = (u: string) => `${process.env.HOST}${u}`;\n"


def _with_url(url: str) -> str:
    return f"/* sent */ return fetch({url}, init);"


def _with_init(init: str) -> str:
    return f"/* sent */ return fetch({_ENV}, {init});"


# As _OWN_REQUESTS, but the rows may not name what the request marked `sent` sends, so it stays reported.
_NOT_OWN_REQUESTS = {
    # The URL the client is given.
    "assigned-again": ("", f'path = path.replace("a", "b");\n  {_MARKED}'),
    "query-appended": ("", f'path += "?v=1";\n  {_MARKED}'),
    "retried-without-the-prefix": (
        "",
        f"/* sent */ const first = fetch({_ENV}, init);\n  return first.catch(() => fetch(`${{process.env.API_URL}}${{path}}`, init));",
    ),
    "retried-through-a-helper": (_SEND_BARE, f"send(path);\n  {_MARKED}"),
    "handed-to-an-unread-sender": ('import { ofetch } from "ofetch";\n', f"ofetch(path);\n  {_MARKED}"),
    "handed-to-an-unknown-function": ("declare const track: any;\n", f"track(path);\n  {_MARKED}"),
    "kept-in-an-object": ("declare const track: any;\n", f"const o = {{ path }};\n  track(o.path);\n  {_MARKED}"),
    "read-through-arguments": ("declare const track: any;\n", f"track(arguments[0]);\n  {_MARKED}"),
    "url-returned": ("", f"if (init?.signal) return {_ENV};\n  {_MARKED}"),
    "url-to-a-constructor": ("", f"new EventSource({_ENV});\n  {_MARKED}"),
    "url-held-twice": ("", f"const url = {_ENV};\n  const again = url;\n  {_with_url('again')}"),
    "sent-through-call": ("", f"/* sent */ return fetch.call(window, {_ENV}, init);"),
    "function-given-to-a-wrapper": (
        (
            "declare const wrap: any;\n"
            f"export const apiFetch = wrap(async (path: string, init?: RequestInit) => {{ {_MARKED} }});\n"
        ),
        "",
    ),
    "calls-itself": ("", f"/* sent */ return fetch({_ENV}, init).catch(() => apiFetch(path));"),
    "both-prefixes": (
        _PREFIX_WHERE_MISSING,
        f"/* sent */ const first = fetch(`${{base}}${{apiPath(path)}}`, init);\n  return first.catch(() => {_ENV_SENT[7:-1]});",
    ),
    "a-choice-not-proven": (
        "",
        _with_url('path.startsWith("/api") ? `${process.env.API_URL}${path}` : ' + _ENV),
    ),
    # What stands before it.
    "unread-after-the-prefix": ("const v = process.env.V;\n", _with_url("`${process.env.API_URL}/api${v}${path}`")),
    "prefix-of-a-parameter": (
        "",
        "const prefix = (init as any).prefix;\n  " + _with_url("`${process.env.API_URL}${prefix}${path}`"),
    ),
    "prefix-of-a-constructor-argument": (
        'class Config { constructor(public prefix: string) {} }\nconst config = new Config("/api");\n',
        _with_url("`${process.env.API_URL}${config.prefix}${path}`"),
    ),
    "base-of-a-parameter": (
        (
            "export function apiFetch(path: string, init?: RequestInit, base?: string) {\n"
            f"  {_with_url('`${base}/api${path}`')}\n}}\n"
        ),
        "",
    ),
    "base-of-a-maker": (
        (
            "function make(base: string) {\n"
            f"  return (path: string, init?: RequestInit) => {{ {_with_url('`${base}/api${path}`')} }};\n}}\n"
            "export const apiFetch = make(process.env.API_URL!);\n"
        ),
        "",
    ),
    "base-of-a-constructor-argument": (
        'class Config { constructor(public base: string) {} }\nconst config = new Config("/v2");\n',
        _with_url("`${config.base}/api${path}`"),
    ),
    "base-of-a-call": ("declare const getBase: () => string;\n", _with_url("`${getBase()}/api${path}`")),
    "base-of-a-let": ("let base = process.env.API_URL;\n", _with_url("`${base}/api${path}`")),
    "two-bases": ("", _with_url("`${process.env.HOST}${process.env.STAGE}/api${path}`")),
    "two-bases-in-two-steps": (
        "",
        f"const url = {_ENV_PATH_URL};\n  /* sent */ return fetch(`${{process.env.HOST}}${{url}}`, init);",
    ),
    "two-bases-through-a-helper-of-the-host": (
        _WITH_HOST,
        f"const url = {_ENV_PATH_URL};\n  /* sent */ return fetch(withHost(url), init);",
    ),
    "two-bases-into-a-helper-of-the-host": (_WITH_HOST, f"/* sent */ return fetch(withHost({_ENV_PATH_URL}), init);"),
    "two-bases-through-a-helper-of-the-url": (_URL, "/* sent */ return fetch(process.env.HOST + url(path), init);"),
    "two-bases-through-two-helpers": (_WITH_HOST + _URL, "/* sent */ return fetch(withHost(url(path)), init);"),
    "two-bases-around-a-helper-that-hands-the-url-back": (
        "function same(u: string) { return u; }\n" + _URL,
        "/* sent */ return fetch(`${process.env.HOST}${same(url(path))}`, init);",
    ),
    "two-bases-where-only-missing": (
        _PREFIX_WHERE_MISSING,
        "const url = `${process.env.BASE_PATH}${apiPath(path)}`;\n  /* sent */ return fetch(`${base}${url}`, init);",
    ),
    "a-base-that-falls-back-to-itself": (
        "",
        f'const base = base || "";\n  {_with_url("`${base}/api${path}`")}',
    ),
    "bases-that-fall-back-to-each-other": ('import { base } from "./a";\n', _with_url("`${base}/api${path}`")),
    "a-shadowed-process": (
        "declare const settings: any;\nconst process = settings;\n",
        _with_url(_ENV),
    ),
    # The init of the request.
    "no-init-passed": ("", f"/* sent */ return fetch({_ENV});"),
    "another-method": ("", _with_init('{ ...init, method: "POST" }')),
    "a-method-before-the-init": ("", _with_init('{ method: "GET", ...init }')),
    "a-computed-member": ("declare const k: string;\n", _with_init('{ ...init, [k]: "PUT" }')),
    "a-second-spread": ("declare const extra: any;\n", _with_init("{ ...init, ...extra }")),
    "an-init-of-its-own": ("", _with_init('{ credentials: "include" }')),
    "init-from-a-function": ("declare const withAuth: any;\n", _with_init("withAuth(init)")),
    "init-with-a-fallback": ("", _with_init("init ?? {}")),
    "init-changed": ("", f'if (init) init.method = "PUT";\n  {_MARKED}'),
    "init-changed-by-a-key": ("", f'(init as any)["method"] = "PUT";\n  {_MARKED}'),
    "init-changed-by-a-function": (_FORCE, f"force(init);\n  {_MARKED}"),
    "init-assigned": ("", f'init = {{ ...init, method: "PUT" }};\n  {_MARKED}'),
    "init-changed-through-arguments": ("", f'arguments[1].method = "PUT";\n  {_MARKED}'),
    "init-kept-in-an-object": (_FORCE, f"const o = {{ init }};\n  force(o.init);\n  {_MARKED}"),
    "init-with-a-default-method": (
        f'export function apiFetch(path: string, init: RequestInit = {{ method: "POST" }}) {{ {_MARKED} }}\n',
        "",
    ),
}


@pytest.mark.parametrize(("prelude", "body"), _NOT_OWN_REQUESTS.values(), ids=_NOT_OWN_REQUESTS)
def test_a_request_behind_a_base_that_the_rows_may_not_name_stays_reported(
    scan_tree: Callable[..., Scan], prelude: str, body: str
) -> None:
    scan, api = _behind_base_scan(scan_tree, prelude, body)
    marked = next(n for n, line in enumerate(api.splitlines(), 1) if "/* sent */" in line)
    assert marked in [p.line for p in scan.kinds("unresolved_frontend_path")]


def test_a_request_behind_a_base_of_a_client_with_another_default_method_stays_reported(
    scan_tree: Callable[..., Scan],
) -> None:
    client = replace(_prefix_client("apiFetch"), default_method="POST")
    scan, _ = _behind_base_scan(scan_tree, "", _ENV_SENT, client)
    assert [p.line for p in scan.kinds("unresolved_frontend_path")] == [2]


def test_a_request_behind_a_base_to_an_inner_client_with_another_base_path_keeps_both_reported(
    scan_tree: Callable[..., Scan],
) -> None:
    prelude = "export function other(path: string) { return fetch(`/v2${path}`); }\n"
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="other", url_arg=0, base_path="/v2")
    scan, api = _behind_base_scan(scan_tree, prelude, f"other(path);\n  {_MARKED}", client)
    marked = next(n for n, line in enumerate(api.splitlines(), 1) if "/* sent */" in line)
    assert marked in [p.line for p in scan.kinds("unresolved_frontend_path")]


@pytest.mark.parametrize(
    "probe",
    [
        f'fetch({_ENV}, {{ method: "HEAD" }});',
        f'fetch({_ENV}, {{ ...init, method: "OPTIONS" }});',
        f"fetch({_ENV});",
    ],
    ids=["head", "options-copy", "no-init"],
)
def test_only_a_request_with_the_clients_own_init_is_not_reported(scan_tree: Callable[..., Scan], probe: str) -> None:
    scan, _ = _behind_base_scan(scan_tree, "", f"{probe}\n  {_ENV_SENT}")
    assert [p.line for p in scan.kinds("unresolved_frontend_path")] == [2]


# A client's module that requests the client's URL behind a base, each with a `PUT`.
_BEHIND_PUT = "{ method: 'PUT' }"
_ORIGIN_CONST = "const API = 'http://localhost:8000';\n"
_BEHIND_CLIENT = "export function api(path) {{ return {request}; }}\n"
BASE_BEFORE_URL = {
    "added": _ORIGIN_CONST + _BEHIND_CLIENT.format(request=f"fetch(API + path, {_BEHIND_PUT})"),
    "a-template": _ORIGIN_CONST + _BEHIND_CLIENT.format(request=f"fetch(`${{API}}${{path}}`, {_BEHIND_PUT})"),
    "a-const": _ORIGIN_CONST
    + f"export function api(path) {{ const url = API + path; return fetch(url, {_BEHIND_PUT}); }}\n",
    "new-url": _ORIGIN_CONST + _BEHIND_CLIENT.format(request=f"fetch(new URL(API + path), {_BEHIND_PUT})"),
    "a-url-object": _ORIGIN_CONST
    + f"export function api(path) {{ const url = new URL(API + path); url.searchParams.set('a', '1');"
    f" return fetch(url.toString(), {_BEHIND_PUT}); }}\n",
    "a-function": _ORIGIN_CONST
    + "const full = (p) => `${API}${p}`;\n"
    + _BEHIND_CLIENT.format(request=f"fetch(full(path), {_BEHIND_PUT})"),
    "a-port": "const API = `http://${window.location.hostname}:8000`;\n"
    + _BEHIND_CLIENT.format(request=f"fetch(API + path, {_BEHIND_PUT})"),
    "a-port-after-a-host": _BEHIND_CLIENT.format(request=f"fetch(window.host + ':8000' + path, {_BEHIND_PUT})"),
    "a-protocol": "const API = `${window.location.protocol}//${window.location.host}`;\n"
    + _BEHIND_CLIENT.format(request=f"fetch(API + path, {_BEHIND_PUT})"),
    "no-scheme": _BEHIND_CLIENT.format(request=f"fetch('//api.example.com' + path, {_BEHIND_PUT})"),
    "a-path-of-the-origin": _BEHIND_CLIENT.format(request=f"fetch('https://api.example.com/v1' + path, {_BEHIND_PUT})"),
    "an-unreadable-base": _BEHIND_CLIENT.format(request=f"fetch(process.env.API + path, {_BEHIND_PUT})"),
    "an-axios-instance": _ORIGIN_CONST
    + "import axios from 'axios';\nconst http = axios.create();\n"
    + _BEHIND_CLIENT.format(request="http.put(API + path)"),
    "axios": _ORIGIN_CONST + "import axios from 'axios';\n" + _BEHIND_CLIENT.format(request="axios.put(API + path)"),
    "a-body-of-the-init": _ORIGIN_CONST
    + "export function api(path, init) { return fetch(API + path, { method: 'PUT', body: init.body }); }\n",
    "a-helper": _ORIGIN_CONST
    + f"const send = (u) => fetch(API + u, {_BEHIND_PUT});\n"
    + _BEHIND_CLIENT.format(request="send(path)"),
    "handed-to-a-helper": _ORIGIN_CONST
    + f"const send = (u) => fetch(u, {_BEHIND_PUT});\n"
    + _BEHIND_CLIENT.format(request="send(API + path)"),
    "xhr": _ORIGIN_CONST
    + "export function api(path) { const x = new XMLHttpRequest(); x.open('PUT', API + path); x.send(); }\n",
}


@pytest.mark.parametrize("wrapper", BASE_BEFORE_URL.values(), ids=BASE_BEFORE_URL)
def test_a_base_before_a_clients_url_leaves_its_method_the_clients(
    scan_tree: Callable[..., Scan], wrapper: str
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    use = "import { api } from '../lib/api.js';\napi('/a');\napi('/b', { method: 'DELETE' });\n"
    scan = scan_tree({"lib/api.js": wrapper, "app/use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.js"] == ["UNKNOWN"] * 2, scan.problems
    said = [(p.line, p.message) for p in scan.problems if p.message.startswith("api call:")]
    assert [line for line, _ in said] == [2, 3], scan.problems
    assert all("at frontend/lib/api.js:" in message for _, message in said), said


# Requests that keep what is read for the client's callers: `api('/a')` and `api('/b', { method: 'DELETE' })`.
BEFORE_URL_KEPT = {
    "an-init-passed-on": (
        _ORIGIN_CONST + "export function api(path, init) { return fetch(API + path, init); }\n",
        "GET DELETE",
    ),
    "a-get": (_ORIGIN_CONST + "export function api(path) { return fetch(API + path); }\n", "GET UNKNOWN"),
    "an-init-not-passed-on": (
        _ORIGIN_CONST + "export function api(path, init) { return fetch(API + path, { cache: 'no-store' }); }\n",
        "GET UNKNOWN",
    ),
    # A path before the URL is another path, which only `base_path` names.
    "a-path": (_BEHIND_CLIENT.format(request=f"fetch('/v2' + path, {_BEHIND_PUT})"), "GET DELETE"),
    "a-query": (
        _BEHIND_CLIENT.format(request=f"fetch('https://t.example.com/r?u=' + path, {_BEHIND_PUT})"),
        "GET DELETE",
    ),
}


@pytest.mark.parametrize(("wrapper", "methods"), BEFORE_URL_KEPT.values(), ids=BEFORE_URL_KEPT)
def test_a_base_before_a_clients_url_keeps_what_it_does_not_change(
    scan_tree: Callable[..., Scan], wrapper: str, methods: str
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    use = "import { api } from '../lib/api.js';\napi('/a');\napi('/b', { method: 'DELETE' });\n"
    scan = scan_tree({"lib/api.js": wrapper, "app/use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.js"] == methods.split(), scan.problems


# Plain scripts share one scope: a function of the client's name with no init parameter is no part of the client where
# its `module` declares one; one with an init of its own is read with it.
@pytest.mark.parametrize(
    ("client", "other", "default", "method"),
    [
        (
            "function api(url) { return fetch(url, { method: 'PUT' }); }",
            "function api(url, init) { return fetch(url, init); }",
            "GET",
            "UNKNOWN",
        ),
        (
            "function api(url) { return fetch(url, { method: 'PUT' }); }",
            "function api(url, init) { return fetch(url, init); }",
            "PUT",
            "PUT",
        ),
        (
            "function api(url, init) { return fetch(url, init); }",
            "function api(url) { return fetch(url, { method: 'PUT' }); }",
            "GET",
            "GET",
        ),
        (
            "function api(url, init) { return fetch(url, init); }",
            "function api(url, init) { return fetch(url, { method: 'PUT' }); }",
            "GET",
            "UNKNOWN",
        ),
        (
            "function api(url) { return fetch(url); }",
            "function api(url, init) { return fetch(url, { method: 'PUT' }); }",
            "GET",
            "UNKNOWN",
        ),
    ],
    ids=["no-init", "no-init-configured-method", "an-init", "another-with-an-init", "no-init-get"],
)
@pytest.mark.parametrize("module", ["lib/a.js", "lib/z.js"])
def test_a_plain_scripts_client_is_read_from_its_module(
    scan_tree: Callable[..., Scan], module: str, client: str, other: str, default: str, method: str
) -> None:
    spec = ClientSpec(
        kind="call", module=f"frontend/{module}", export="api", url_arg=0, init_arg=1, default_method=default
    )
    tree = {module: f"{client}\n", "lib/m.js": f"{other}\n", "app/use.js": "api('/a');\n"}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, spec)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.js"] == [method], scan.problems


# Each kind of client that reads a method, requesting behind an origin with another than its caller's.
_ORIGIN_REQUEST = "fetch(API + {url}, {{ method: 'PUT' }})"
BASE_BEFORE_URL_KINDS = {
    "method": (
        {"kind": "method", "member": "send", "url_arg": 0, "init_arg": 1},
        f"export class Api {{ send(path, init) {{ return {_ORIGIN_REQUEST.format(url='path')}; }} }}\nexport const api = new Api();\n",
        "api.send('/a', { method: 'DELETE' });",
        "Api",
    ),
    "options": (
        {"kind": "options", "options_arg": 0, "url_property": "url", "method_property": "method"},
        f"export function api(o) {{ return {_ORIGIN_REQUEST.format(url='o.url')}; }}\n",
        "api({ url: '/a', method: 'DELETE' });",
        "api",
    ),
    "instance": (
        {"kind": "instance"},
        f"export const api = {{ request: (config) => {_ORIGIN_REQUEST.format(url='config.url')} }};\n",
        "api.request({ url: '/a', method: 'DELETE' });",
        "api",
    ),
}


@pytest.mark.parametrize(
    ("options", "module", "call", "export"), BASE_BEFORE_URL_KINDS.values(), ids=BASE_BEFORE_URL_KINDS
)
def test_a_base_before_a_url_is_read_for_each_kind_of_client(
    scan_tree: Callable[..., Scan], options: dict[str, Any], module: str, call: str, export: str
) -> None:
    client = ClientSpec(module="frontend/lib/api.js", export=export, **options)
    use = f"import {{ api }} from '../lib/api.js';\n{call}\n"
    scan = scan_tree(
        {"lib/api.js": _ORIGIN_CONST + module, "app/use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client))
    )
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.js"] == ["UNKNOWN"], scan.problems


@pytest.mark.parametrize(
    "namesake",
    [
        "function api(url, init) { return fetch(url, { ...init, method: 'PUT' }); }",
        "function api(url, body) { return fetch(url, { method: 'POST', body }); }",
    ],
    ids=["an-init-of-its-own", "a-body"],
)
def test_a_script_that_calls_its_own_namesake_is_not_listed_with_the_clients_method(
    scan_tree: Callable[..., Scan], namesake: str
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    tree = {
        "lib/api.js": "function api(url, init) { return fetch(url, init); }\n",
        "app/admin.js": f"{namesake}\napi('/a');\napi('/b', {{ method: 'DELETE' }});\n",
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    rows = [c["method"] for c in scan.calls if c["file"] == "frontend/app/admin.js" and c["client"] == "api"]
    assert rows == ["UNKNOWN", "UNKNOWN"], scan.problems


_LOAD = "const load = (u) => fetch(API + u);\n"
_UMI = "import request from 'umi-request';\n"


def _api_of(body: str, head: str = _LOAD) -> str:
    return _ORIGIN_CONST + head + f"export function api(path, body) {{ {body} }}\n"


def _method_of_api(scan_tree: Callable[..., Scan], wrapper: str) -> tuple[Scan, list[str]]:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    use = "import { api } from '../lib/api.js';\napi('/a', { x: 1 });\n"
    scan = scan_tree({"lib/api.js": wrapper, "app/use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    return scan, [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.js"]


# A client, or a helper of it, that requests behind an origin and also hands the URL to a call the scan does not read.
# Without the origin the request is not found, so what is sent is not known, and reading the origin keeps that.
SECOND_SENDERS = {
    "ajax": _api_of("if (body) return $.ajax({ url: API + path, method: 'POST', data: body }); return load(path);"),
    "ajax-options-in-a-const": _api_of(
        "const o = { url: API + path, method: 'POST', data: body }; if (body) return $.ajax(o); return load(path);"
    ),
    "a-post-in-the-helper": _api_of(
        "return send(path, body);",
        "async function send(u, data) { if (data) return $.post(API + u, data); return fetch(API + u); }\n",
    ),
    "a-beacon": _api_of("if (body) return navigator.sendBeacon(API + path, body); return load(path);"),
    "umi-in-the-helper": _api_of(
        "return send(path, body);",
        _UMI + "function send(u, d) { if (d) return request.post(API + u, { data: d }); return fetch(API + u); }\n",
    ),
}
# Calls that name the URL their own way: `url` is the URL, `path` the part behind the origin.
_OWN_WAYS = {
    "tus": "new tus.Upload(body, {{ endpoint: {url} }})",
    "a-uri": "request({{ uri: {url}, method: 'POST' }})",
    "a-path": "send({{ path: {path}, method: 'POST' }})",
    "a-worker": "worker.postMessage({{ url: {url}, method: 'POST' }})",
    "a-match": "client.match({url}, {{ method: 'POST' }})",
    "an-uploader": "new Uploader({{ url: {url}, method: 'POST' }})",
}
SECOND_SENDERS |= {
    f"{name}-in-the-client": _api_of(
        f"if (body) return {way.format(url='API + path', path='path')}; return load(path);"
    )
    for name, way in _OWN_WAYS.items()
}
SECOND_SENDERS |= {
    f"{name}-in-the-helper": _api_of(
        "return upload(path, body);",
        f"function upload(u, body) {{ if (body) return {way.format(url='API + u', path='u')}; return fetch(API + u); }}\n",
    )
    for name, way in _OWN_WAYS.items()
}


@pytest.mark.parametrize("wrapper", SECOND_SENDERS.values(), ids=SECOND_SENDERS)
def test_a_second_sender_beside_a_request_behind_an_origin_is_unknown(
    scan_tree: Callable[..., Scan], wrapper: str
) -> None:
    scan, methods = _method_of_api(scan_tree, wrapper)
    assert methods == ["UNKNOWN"], scan.problems
    said = [p.message for p in scan.problems if p.message.startswith("api call:")]
    assert len(said) == 1, scan.problems
    assert "at frontend/lib/api.js:" in said[0], said


# Reading an origin never turns UNKNOWN into a method: each answers as it does without reading one. A helper that
# requests behind an origin is not found so. A second sender spelled out, its URL encoded or not, makes the method
# `UNKNOWN`.
AS_WITHOUT_THE_ORIGIN = {
    "a-helper-and-a-log": (_api_of("console.log('get', path); return load(path);"), "UNKNOWN"),
    "a-helper-and-tests-of-the-url": (
        _api_of("if (path.startsWith('/x')) throw new Error(path); return load(path);"),
        "UNKNOWN",
    ),
    "a-function-that-builds-it": (
        _api_of("return fetch(API + clean(path));", "const clean = (u) => u;\n"),
        "GET",
    ),
    "encoded": (_api_of("return fetch(encodeURI(API + path));", ""), "GET"),
    "an-object-that-names-its-method-type": (
        _api_of("if (body) return $.ajax({ url: API + path, type: 'POST', data: body }); return load(path);"),
        "UNKNOWN",
    ),
    "an-object-with-no-method": (
        _api_of("if (body) return request.post(API + path, { data: body }); return load(path);", _UMI + _LOAD),
        "UNKNOWN",
    ),
    "the-init-handed-on": (
        _api_of("if (body) return $.post(API + encodeURI(path), body); return load(path);"),
        "UNKNOWN",
    ),
    "an-axios-request": (
        _api_of(
            "if (body) return axios.post(API + encodeURI(path), body); return load(path);",
            "import axios from 'axios';\n" + _LOAD,
        ),
        "UNKNOWN",
    ),
    "a-helper-beside-a-request-of-its-own": (
        _api_of("if (body) return load(path); return fetch(API + path);"),
        "GET",
    ),
    "a-post-beside-a-request-of-its-own": (
        _api_of("if (body) return $.post(API + path, body); return fetch(API + path);", ""),
        "UNKNOWN",
    ),
    "an-ajax-beside-a-request-of-its-own": (
        _api_of(
            "if (body) return $.ajax({ url: API + path, method: 'POST', data: body }); return fetch(API + path);", ""
        ),
        "UNKNOWN",
    ),
    "a-beacon-beside-a-request-of-its-own": (
        _api_of("if (body) return navigator.sendBeacon(API + path, body); return fetch(API + path);", ""),
        "UNKNOWN",
    ),
    "umi-beside-a-request-of-its-own": (
        _api_of("if (body) return request.post(API + path, { data: body }); return fetch(API + path);", _UMI),
        "UNKNOWN",
    ),
    "a-helper-that-sends-beside-a-request-of-its-own": (
        _api_of(
            "if (body) return post(API + path, body); return fetch(API + path);",
            "const post = (u, b) => $.ajax({ url: u, method: 'POST', data: b });\n",
        ),
        "UNKNOWN",
    ),
    "a-helper-that-passes-it-on-and-sends": (
        _api_of("return send(API + path, body);", "function send(u, d) { if (d) $.post(u, d); return fetch(u, d); }\n"),
        "UNKNOWN",
    ),
    "an-origin-handed-to-a-helper-that-passes-it-on": (
        _api_of("if (body) return $.post(path, body); return send(API + path);", "const send = (u) => fetch(u);\n"),
        "UNKNOWN",
    ),
}


@pytest.mark.parametrize(("wrapper", "method"), AS_WITHOUT_THE_ORIGIN.values(), ids=AS_WITHOUT_THE_ORIGIN)
def test_reading_an_origin_only_makes_a_method_stricter(
    scan_tree: Callable[..., Scan], wrapper: str, method: str
) -> None:
    scan, methods = _method_of_api(scan_tree, wrapper)
    assert methods == [method], scan.problems


# A test that asks whether there is an init, joined with one of its method, is read along each caller's branch.
@pytest.mark.parametrize(
    "condition",
    [
        "!init || init.method === 'GET'",
        "!init || !init.method",
        "init?.method === 'GET' || !init",
        "!(init && init.method !== 'GET')",
    ],
)
@pytest.mark.parametrize("base", ["", "API + "], ids=["as-given", "behind-an-origin"])
def test_a_test_of_whether_there_is_an_init_is_decided_for_a_caller_that_gives_one(
    scan_tree: Callable[..., Scan], condition: str, base: str
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    wrapper = _ORIGIN_CONST + (
        f"export function api(path, init) {{ if ({condition}) return fetch({base}path, {{ cache: 'no-store' }});"
        f" return fetch({base}path, init); }}\n"
    )
    use = "import { api } from '../lib/api.js';\napi('/a');\napi('/b', { method: 'DELETE' });\napi('/c', { method: 'GET' });\n"
    scan = scan_tree({"lib/api.js": wrapper, "app/use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    methods = [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.js"]
    assert methods == ["GET", "DELETE", "GET"], scan.problems


@pytest.mark.parametrize(
    ("client_body", "call"),
    [
        (
            (
                "function norm(x) { x = x && x.body ? x : null; return x; }\n"
                "export async function api(path, init) { if (!norm(init) || init.method === 'GET') "
                "return fetch(path, { cache: 'no-store' }); return fetch(path, init); }\n"
            ),
            "api('/b', { method: 'DELETE' });",
        ),
        (
            (
                "const isPublic = (p) => p.length > 1;\n"
                "export async function api(path, init) { init = isPublic(path) ? undefined : init; "
                "if (!init || init.method === 'GET') return fetch(path, { method: 'PUT' }); return fetch(path, init); }\n"
            ),
            "api('/m', { method: 'GET' });",
        ),
    ],
    ids=["a-helper-that-may-give-null", "an-init-the-client-drops"],
)
def test_an_init_that_may_have_been_replaced_is_not_taken_as_given(
    scan_tree: Callable[..., Scan], client_body: str, call: str
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    use = f"import {{ api }} from '../lib/api.js';\n{call}\n"
    scan = scan_tree({"lib/api.js": client_body, "app/use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.js"] == ["UNKNOWN"], scan.problems


def _prop_scan(scan_tree: Callable[..., Scan], use: str) -> tuple[list[tuple[str, str]], list[int]]:
    """The (method, URL) rows of one module of components and hooks, and the lines named as unread."""
    api = "export function apiFetch(path: string, init?: RequestInit) { return fetch(path, init); }\n"
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1)
    tree = {"tsconfig.json": TSCONFIG, "lib/api.ts": api, "lib/use.tsx": 'import { apiFetch } from "./api";\n' + use}
    scan = scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC, client)))
    assert not scan.kinds("analysis_failed")
    rows = sorted((c["method"], render(u)) for c in scan.calls for u in c["urls"])
    return rows, sorted({p.line for p in scan.kinds("unresolved_prop_value") if p.line is not None})


def _gets(*urls: str) -> list[tuple[str, str]]:
    return [("GET", url) for url in urls]


_PAIRS = 'useAct("/users", "/list");\nuseAct("/things", "/mine");\n'
# (module, rows, lines named as unread)
_VALUES_OF_ONE_CALLER: dict[str, tuple[str, list[tuple[str, str]], list[int]]] = {
    "two-parameters": (
        "function useAct(base: string, op: string) { return apiFetch(`${base}${op}`); }\n" + _PAIRS,
        _gets("/things/mine", "/users/list"),
        [],
    ),
    "destructured-names": (
        (
            "function useAct({ base, op }: { base: string; op: string }) { return apiFetch(`${base}${op}`); }\n"
            'useAct({ base: "/users", op: "/list" });\nuseAct({ base: "/things", op: "/mine" });\n'
        ),
        _gets("/things/mine", "/users/list"),
        [],
    ),
    "members-of-a-parameter": (
        (
            "function useAct(o: { base: string; op: string }) { return apiFetch(`${o.base}${o.op}`); }\n"
            'useAct({ base: "/users", op: "/list" });\nuseAct({ base: "/things", op: "/mine" });\n'
        ),
        _gets("/things/mine", "/users/list"),
        [],
    ),
    "props-of-a-component": (
        (
            "function Act({ base, op }: { base: string; op: string }) { apiFetch(`${base}${op}`); return null; }\n"
            'export const A = () => <><Act base="/users" op="/list" /><Act base="/things" op="/mine" /></>;\n'
        ),
        _gets("/things/mine", "/users/list"),
        [],
    ),
    "one-parameter-twice": (
        (
            "function useAct(base: string) { return apiFetch(`${base}/x${base}`); }\n"
            'useAct("/users");\nuseAct("/things");\n'
        ),
        _gets("/things/x/things", "/users/x/users"),
        [],
    ),
    "templates-of-an-outer-component": (
        (
            "function Panel({ a, b }: { a: string; b: string }) { apiFetch(`${a}${b}`); return null; }\n"
            "function Outer({ x, y }: { x: string; y: string }) { return <Panel a={`/a/${x}`} b={`/b/${y}`} />; }\n"
            'export const A = () => <><Outer x="1" y="2" /><Outer x="3" y="4" /></>;\n'
        ),
        _gets("/a/1/b/2", "/a/3/b/4"),
        [],
    ),
    "a-choice-for-one-of-them": (
        (
            "declare const c: boolean;\n"
            "function useAct(base: string, op: string) { return apiFetch(`${base}${op}`); }\n"
            'useAct(c ? "/users" : "/things", "/list");\n'
        ),
        _gets("/things/list", "/users/list"),
        [],
    ),
    "a-choice-for-both": (
        (
            "declare const c: boolean;\n"
            "function useAct(base: string, op: string) { return apiFetch(`${base}${op}`); }\n"
            'useAct(c ? "/users" : "/things", c ? "/list" : "/mine");\n'
        ),
        [],
        [4],
    ),
}

_BRANCHED = 'useSave("/a", true);\nuseSave("/b", false);\n'
_EITHER = 'apiFetch(url, { method: "POST" });\n  else apiFetch(url, { method: "PUT" });\n}\n'
_POST_A_PUT_B = [("POST", "/a"), ("PUT", "/b")]
_EVERY_PAIR = [("POST", "/a"), ("POST", "/b"), ("PUT", "/a"), ("PUT", "/b")]
_REQUESTS_UNDER_A_TEST: dict[str, tuple[str, list[tuple[str, str]], list[int]]] = {
    "if-else": (
        f"function useSave(url: string, isNew: boolean) {{\n  if (isNew) {_EITHER}{_BRANCHED}",
        _POST_A_PUT_B,
        [],
    ),
    "a-ternary": (
        "function useSave(url: string, isNew: boolean) {\n"
        '  return isNew ? apiFetch(url, { method: "POST" }) : apiFetch(url, { method: "PUT" });\n}\n' + _BRANCHED,
        _POST_A_PUT_B,
        [],
    ),
    "an-early-return-and-and": (
        "function useSave(url: string, isNew: boolean) {\n"
        '  isNew && apiFetch(url, { method: "POST" });\n'
        "  if (isNew) return;\n"
        '  apiFetch(url, { method: "PUT" });\n}\n' + _BRANCHED,
        _POST_A_PUT_B,
        [],
    ),
    "a-switch": (
        (
            "function useSave(url: string, kind: string) {\n  switch (kind) {\n"
            '    case "new": return apiFetch(url, { method: "POST" });\n'
            '    default: return apiFetch(url, { method: "PUT" });\n  }\n}\n'
            'useSave("/a", "new");\nuseSave("/b", "old");\n'
        ),
        _POST_A_PUT_B,
        [],
    ),
    "a-compared-constant-held-by-a-const": (
        (
            "enum Mode { New, Old }\nconst NEW = 'new';\n"
            "function useSave(url: string, mode: string) {\n  const creating = mode === NEW;\n"
            f'  if (creating) {_EITHER}useSave("/a", NEW);\nuseSave("/b", "old");\n'
        ),
        [],
        [9, 10],
    ),
    "a-flag-of-a-component": (
        (
            "function Save({ url, isNew }: { url: string; isNew?: boolean }) {\n"
            '  if (isNew) apiFetch(url, { method: "POST" });\n'
            '  else apiFetch(url, { method: "PUT" });\n  return null;\n}\n'
            'export const A = () => <><Save url="/a" isNew /><Save url="/b" /></>;\n'
        ),
        _POST_A_PUT_B,
        [],
    ),
    "a-member-of-props": (
        (
            "function Save(props: { url: string; isNew: boolean }) {\n  const { isNew } = props;\n"
            '  if (isNew) apiFetch(props.url, { method: "POST" });\n'
            '  else apiFetch(props.url, { method: "PUT" });\n  return null;\n}\n'
            'export const A = () => <><Save url="/a" isNew={true} /><Save url="/b" isNew={false} /></>;\n'
        ),
        [],
        [8],
    ),
    "an-else-that-goes-on": (
        "function useSave(url: string, isNew: boolean) {\n"
        '  if (!isNew) {\n    apiFetch(url, { method: "PUT" });\n    return;\n  } else {\n    console.log(url);\n  }\n'
        '  apiFetch(url, { method: "POST" });\n}\n' + _BRANCHED,
        _POST_A_PUT_B,
        [],
    ),
    "a-member-of-an-optional-object": (
        (
            "function useSave(url: string, o?: { isNew?: boolean }) {\n"
            '  if (o?.isNew) apiFetch(url, { method: "POST" });\n  else apiFetch(url, { method: "PUT" });\n}\n'
            'useSave("/a", { isNew: true });\nuseSave("/b");\n'
        ),
        [("POST", "/b"), ("PUT", "/b")],
        [6],
    ),
    "a-hook-result-made-from-an-argument": (
        (
            "declare function useQuery(id: string): boolean;\n"
            "function useGet(url: string, id: string) {\n  const found = useQuery(id);\n  if (found) apiFetch(url);\n}\n"
            'useGet("/a", "1");\n'
        ),
        _gets("/a"),
        [],
    ),
    "a-default-that-passes-the-test": (
        (
            "function useGet(url: string, enabled = true) { if (enabled) apiFetch(url); }\n"
            'useGet("/a");\nuseGet("/b", false);\n'
        ),
        _gets("/a"),
        [],
    ),
    "a-test-no-caller-passes": (
        'function useGet(url: string, debug?: boolean) { if (debug) apiFetch(url); }\nuseGet("/a");\n',
        [],
        [2],
    ),
    "a-value-known-at-run-time": (
        (
            "declare const flag: boolean;\n"
            f'function useSave(url: string, isNew: boolean) {{\n  if (isNew) {_EITHER}useSave("/a", flag);\n'
            'useSave("/b", flag);\n'
        ),
        _EVERY_PAIR,
        [],
    ),
    "a-test-of-something-else": (
        (
            "declare const ready: boolean;\n"
            "function useGet(url: string, id: string) { if (ready) apiFetch(url); }\n"
            'useGet("/a", "1");\n'
        ),
        _gets("/a"),
        [],
    ),
    "a-test-that-cannot-be-decided": (
        (
            "declare function creates(kind: string): boolean;\n"
            f'function useSave(url: string, kind: string) {{\n  if (creates(kind)) {_EITHER}useSave("/a", "new");\n'
        ),
        [],
        [7],
    ),
}

_GET_EITHER = 'return apiFetch(url.startsWith("/api") ? url : `/things${url}`); }\n'
_URLS_UNDER_A_TEST: dict[str, tuple[str, list[tuple[str, str]], list[int]]] = {
    "the-parameter-in-both-branches": (
        f'function useGet(url: string) {{ {_GET_EITHER}useGet("/list");\n',
        _gets("/things{unknown:url}"),
        [3],
    ),
    "a-caller-of-each-branch": (
        f'function useGet(url: string) {{ {_GET_EITHER}useGet("/list");\nuseGet("/api/log");\n',
        _gets("/things{unknown:url}"),
        [3, 4],
    ),
    "a-chosen-prefix": (
        (
            'function useGet(url: string) { return apiFetch(`${url.startsWith("/v2") ? "" : "/v1"}${url}`); }\n'
            'useGet("/list");\nuseGet("/v2/mine");\n'
        ),
        _gets("/v1{unknown:url}"),
        [3, 4],
    ),
    "held-by-a-const": (
        (
            "function useGet(id: string, kind: string) {\n"
            '  const url = kind === "a" ? `/a/${id}` : `/b/${id}`;\n  return apiFetch(url);\n}\n'
            'useGet("1", "a");\nuseGet("2", "b");\n'
        ),
        _gets("/a/1", "/b/2"),
        [],
    ),
}

_URLS_UNDER_A_TEST |= {
    "a-template-passed": (
        (f"declare const id: string;\nfunction useGet(url: string) {{ {_GET_EITHER}useGet(`/list/${{id}}`);\n"),
        _gets("/things{unknown:url}"),
        [4],
    ),
    "a-choice-that-cannot-be-decided": (
        (
            "declare function absolute(url: string): boolean;\n"
            "function useGet(url: string) { return apiFetch(absolute(url) ? url : `/things${url}`); }\n"
            'useGet("/list");\n'
        ),
        _gets("/things{unknown:url}"),
        [4],
    ),
}

_OR_C = "return apiFetch(o.url ?? '/c'); }\n"
_DEFAULTS_OF_A_PARAMETER: dict[str, tuple[str, list[tuple[str, str]], list[int]]] = {
    "of-an-object-read-by-member": (
        (
            'function useGet(o: { url?: string } = { url: "/b" }) { return apiFetch(o.url!); }\n'
            'useGet({ url: "/a" });\nuseGet();\n'
        ),
        _gets("/a", "/b"),
        [],
    ),
    "of-an-object-destructured": (
        (
            'function useGet({ url }: { url?: string } = { url: "/b" }) { return apiFetch(url!); }\n'
            'useGet({ url: "/a" });\nuseGet();\n'
        ),
        _gets("/a", "/b"),
        [],
    ),
    "of-a-name-the-caller-leaves-out": (
        (
            'function useGet({ url = "/d" }: { url?: string } = { url: "/b" }) { return apiFetch(url); }\n'
            "useGet({});\nuseGet();\n"
        ),
        _gets("/b", "/d"),
        [],
    ),
    "of-a-pattern-inside-another": (
        (
            'function useGet({ a: { url } = { url: "/b" } }: { a?: { url: string } }) { return apiFetch(url); }\n'
            "useGet({});\n"
        ),
        _gets("/b"),
        [],
    ),
    "that-is-not-a-literal": (
        (
            "declare function base(): { url?: string };\n"
            f"function useGet(o: {{ url?: string }} = base()) {{ {_OR_C}"
            'useGet({ url: "/a" });\nuseGet();\n'
        ),
        [("GET", "/a"), ("GET", "/c")],
        [5],
    ),
}


@pytest.mark.parametrize(
    ("use", "rows", "unread"),
    [
        *_VALUES_OF_ONE_CALLER.values(),
        *_REQUESTS_UNDER_A_TEST.values(),
        *_URLS_UNDER_A_TEST.values(),
        *_DEFAULTS_OF_A_PARAMETER.values(),
    ],
    ids=[*_VALUES_OF_ONE_CALLER, *_REQUESTS_UNDER_A_TEST, *_URLS_UNDER_A_TEST, *_DEFAULTS_OF_A_PARAMETER],
)
def test_prop_flow_keeps_each_callers_values_and_branches_together(
    scan_tree: Callable[..., Scan], use: str, rows: list[tuple[str, str]], unread: list[int]
) -> None:
    assert _prop_scan(scan_tree, use) == (rows, unread)


_HOOK_GET = 'export function useGet(url: string) { return apiFetch(url); }\nuseGet("/a");\n'
_CELL = "export function UrlCell({ url }: { url: string }) { apiFetch(url); return null; }\ndeclare const q: string;\n"
# (module, lines of the sites whose value is unknown)
_SITES_THROUGH_A_MEMBER: dict[str, tuple[str, list[int]]] = {
    "typed-by-an-interface": (
        (
            "interface Api { useGet: (url: string) => void }\nconst api: Api = { useGet };\n"
            'declare const q: string;\napi.useGet(q);\napi.useGet("/c");\n'
        ),
        [7, 8],
    ),
    "a-method-of-a-type": (
        "declare const api: { useGet(url: string): void };\napi.useGet('/c');\n",
        [5],
    ),
    "under-another-name-in-an-interface": (
        "interface Api { load(url: string): void }\nconst api: Api = { load: useGet };\napi.load('/c');\n",
        [6],
    ),
    "a-shorthand-member": (_CELL + "const t = { UrlCell };\nexport const A = () => <t.UrlCell url={q} />;\n", [5]),
    "a-member-written-again": (
        _CELL + "const t = { Cell: UrlCell };\ndeclare const Other: typeof UrlCell;\nt.Cell = Other;\n"
        "export const A = () => <t.Cell url={q} />;\n",
        [7],
    ),
    "a-member-that-is-a-choice": (
        _CELL + "declare const on: boolean, Other: typeof UrlCell;\nconst t = { Cell: on ? UrlCell : Other };\n"
        'export const A = () => <t.Cell url="/b" />;\n',
        [6],
    ),
    "a-variable-that-is-a-choice": (
        (
            _CELL + "declare const on: boolean, Other: typeof UrlCell;\nconst X = on ? UrlCell : Other;\n"
            'export const A = () => <X url="/b" />;\n'
        ),
        [6],
    ),
    "a-renamed-member": (_CELL + "const t = { Cell: UrlCell };\nexport const A = () => <t.Cell url={q} />;\n", [5]),
}


@pytest.mark.parametrize(("use", "unread"), _SITES_THROUGH_A_MEMBER.values(), ids=_SITES_THROUGH_A_MEMBER)
def test_a_site_through_a_member_keeps_the_value_unknown(
    scan_tree: Callable[..., Scan], use: str, unread: list[int]
) -> None:
    if "UrlCell" in use:
        use += 'export const B = () => <UrlCell url="/a" />;\n'
    else:
        use = _HOOK_GET + use
    rows, lines = _prop_scan(scan_tree, use)
    assert rows == _gets("/a")
    assert lines == unread


def test_hooks_of_one_name_in_two_page_scripts_keep_their_callers(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "a.js": 'function useLoad(url) { return fetch(url); }\nuseLoad("/a");\n',
        "b.js": 'function useLoad(url) { return fetch(url, { method: "POST" }); }\nuseLoad("/b");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC,)))
    assert sorted((c["method"], render(u)) for c in scan.calls for u in c["urls"]) == [("GET", "/a"), ("POST", "/b")]
    assert not scan.kinds("unresolved_prop_value")


def test_a_page_script_with_no_hook_of_its_own_passes_an_unknown_value(scan_tree: Callable[..., Scan]) -> None:
    tree = {
        "a.js": 'function useLoad(url) { return fetch(url); }\nuseLoad("/a");\n',
        "b.js": 'function useLoad(url) { return fetch(url, { method: "POST" }); }\nuseLoad("/b");\n',
        "c.js": 'useLoad("/c");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC,)))
    assert sorted((c["method"], render(u)) for c in scan.calls for u in c["urls"]) == [("GET", "/a"), ("POST", "/b")]
    assert {(p.file, p.line) for p in scan.kinds("unresolved_prop_value")} == {("frontend/c.js", 1)}


_POST_OR_PUT = 'if (isNew) apiFetch(url, { method: "POST" });\n  else apiFetch(url, { method: "PUT" });\n'
_UNLESS_DISABLED = "if (!enabled) return null; apiFetch(url); return null; }\n"
_CHAIN = "".join(f"  const a{n} = a{n - 1} && a{n - 1};\n" for n in range(1, 41))
# A site is left out only on a value that is proven: (module, rows, lines named as unread).
_PROVEN_OR_KEPT: dict[str, tuple[str, list[tuple[str, str]], list[int]]] = {
    "a-default-of-a-destructuring-in-the-body": (
        (
            "function useGet(url: string, opts: { enabled?: boolean } = {}) {\n"
            f"  const {{ enabled = true }} = opts; {_UNLESS_DISABLED}"
            'useGet("/a");\nuseGet("/b", { enabled: true });\nuseGet("/c", { enabled: false });\n'
        ),
        [],
        [4, 5, 6],
    ),
    "a-default-of-props-taken-apart-in-the-body": (
        (
            "function List(props: { url: string; enabled?: boolean }) {\n"
            f"  const {{ url, enabled = true }} = props; apiFetch(props.url); {_UNLESS_DISABLED}"
            'export const A = () => <><List url="/a" /><List url="/b" enabled={false} /></>;\n'
        ),
        _gets("/a", "/b"),
        [],
    ),
    "undefined-written-takes-the-default": (
        (
            "function useGet(url: string, enabled = true) { if (enabled) apiFetch(url); }\n"
            'useGet("/a", undefined);\nuseGet("/b", void 0);\nuseGet("/c", false);\n'
        ),
        _gets("/a", "/b"),
        [],
    ),
    "a-member-written-undefined": (
        (
            "function useGet(url: string, { enabled = true }: { enabled?: boolean }) { if (enabled) apiFetch(url); }\n"
            'useGet("/a", { enabled: undefined });\n'
        ),
        _gets("/a"),
        [],
    ),
    "an-attribute-written-undefined": (
        (
            "function List({ url, on = true }: { url: string; on?: boolean }) { if (on) apiFetch(url); return null; }\n"
            'export const A = () => <List url="/a" on={undefined} />;\n'
        ),
        _gets("/a"),
        [],
    ),
    "a-compared-default-for-undefined": (
        (
            'function useSave(url: string, mode = "new") {\n'
            f'  const isNew = mode === "new";\n  {_POST_OR_PUT}}}\nuseSave("/a", undefined);\n'
        ),
        [],
        [7],
    ),
    "a-member-a-spread-may-replace": (
        (
            "function useList(url: string, opts?: { paged?: boolean }) {\n"
            "  const o = { paged: false, ...opts };\n  return apiFetch(o.paged ? `${url}/page` : url);\n}\n"
            'useList("/teams", { paged: true });\n'
        ),
        [],
        [6],
    ),
    "a-member-of-one-of-several-objects": (
        (
            "const KINDS: Record<string, { v2?: boolean }> = { old: {}, next: { v2: true } };\n"
            "function useTeams(url: string, kind: string) {\n"
            "  const cfg = KINDS[kind];\n  return apiFetch(cfg.v2 ? `/v2${url}` : url);\n}\n"
            'useTeams("/teams", "next");\n'
        ),
        _gets("/v2{unknown:url}"),
        [7],
    ),
    "a-function-declared-below-an-early-return": (
        (
            "function useSave(url: string, simple: boolean) {\n"
            '  if (simple) return apiFetch(url, { method: "PUT" });\n'
            '  function save() { apiFetch(url, { method: "POST" }); }\n  return save();\n}\n'
            'useSave("/a", true);\n'
        ),
        [("POST", "/a"), ("PUT", "/a")],
        [],
    ),
    "a-default-prop": (
        (
            "function Save({ url, isNew }: { url: string; isNew?: boolean }) {\n"
            f"  {_POST_OR_PUT}  return null;\n}}\nSave.defaultProps = {{ isNew: true }};\n"
            'export const A = () => <><Save url="/a" /><Save url="/b" isNew={false} /></>;\n'
        ),
        [],
        [8],
    ),
    "a-url-from-a-default-prop": (
        (
            'function Get({ url = "/no" }: { url?: string }) { apiFetch(url); return null; }\n'
            'Get.defaultProps = { url: "/d" };\nexport const A = () => <><Get /><Get url="/a" /></>;\n'
        ),
        _gets("/a"),
        [4],
    ),
    "a-recursive-closure": (
        (
            "declare const tree: any;\nfunction useGet(url: string, root: any) {\n"
            "  const isOk = (n: any): boolean =>\n"
            "    !n || n.ok || isOk(n.left) || isOk(n.right) || n.kids.some((k: any) => isOk(k));\n"
            "  if (isOk(root)) apiFetch(url);\n}\n"
            'useGet("/a", tree);\n'
        ),
        _gets("/a"),
        [],
    ),
    "consts-that-each-name-the-last-twice": (
        (
            "function useGet(url: string, on: boolean) {\n  const a0 = on && on;\n"
            f"{_CHAIN}  if (a40) apiFetch(url);\n}}\n"
            'useGet("/a", true);\nuseGet("/b", false);\n'
        ),
        # Past max_eval_depth, so not proven.
        [],
        [46, 47],
    ),
    "a-rest-parameter": (
        ('function useGet(url: string, ...flags: boolean[]) { if (flags) apiFetch(url); }\nuseGet("/a", false);\n'),
        [],
        [3],
    ),
    "a-name-of-an-array": (
        ('function useGet(url: string, [on]: boolean[]) { if (on) apiFetch(url); }\nuseGet("/a", [true]);\n'),
        [],
        [3],
    ),
    "a-rest-of-an-object": (
        (
            "function useGet({ url, ...more }: { url: string; on?: boolean }) { if (more.on) apiFetch(url); }\n"
            'useGet({ url: "/a", on: true });\n'
        ),
        [],
        [3],
    ),
    "a-default-taken-from-no-parameter": (
        (
            "const CONFIG: { on?: boolean } = { on: true };\n"
            "function useGet(url: string) { const { on = false } = CONFIG; if (on) apiFetch(url); }\n"
            'useGet("/a");\n'
        ),
        _gets("/a"),
        [],
    ),
    "an-enum-member-with-no-value-written": (
        (
            "enum Mode { New, Old }\nfunction useSave(url: string, mode: Mode) {\n"
            f"  const isNew = mode === Mode.New;\n  {_POST_OR_PUT}}}\n"
            'useSave("/a", Mode.New);\n'
        ),
        [],
        [8],
    ),
    "a-member-the-hook-writes": (
        (
            "function useGet(url: string, opts: { on: boolean }) { opts.on = true; if (opts.on) apiFetch(url); }\n"
            'useGet("/a", { on: false });\n'
        ),
        [],
        [3],
    ),
    "a-member-of-a-default-the-hook-writes": (
        (
            "function useGet(url: string, o: { on?: boolean } = {}) { o.on = true; if (o.on) apiFetch(url); }\n"
            'useGet("/a");\n'
        ),
        [],
        [3],
    ),
    "a-switch-on-a-template": (
        (
            "declare const id: string;\nfunction useSave(url: string) {\n  switch (url) {\n"
            '    case "/x": return apiFetch(url, { method: "POST" });\n'
            '    default: return apiFetch(url, { method: "PUT" });\n  }\n}\n'
            "useSave(`/x/${id}`);\n"
        ),
        [],
        [9],
    ),
    "a-negative-number": (
        (
            "function useGet(url: string, page: number) { if (page === -1) apiFetch(url); }\n"
            'useGet("/a", -1);\nuseGet("/b", 2);\n'
        ),
        [],
        [3, 4],
    ),
    "a-written-value-compared-otherwise": (
        (
            "function useGet(url: string, page: number) { if (page > 0) apiFetch(url); }\n"
            'useGet("/a", -1);\nuseGet("/b", 1 + 1);\n'
        ),
        [],
        [3, 4],
    ),
    "a-member-assigned-after-the-object": (
        (
            "function Item({ url }: { url: string }) { apiFetch(url); return null; }\n"
            "function Panel() { return null; }\nPanel.Item = Item;\n"
            'export const A = () => <><Item url="/b" /><Panel.Item url="/a" /></>;\n'
        ),
        _gets("/b"),
        [5],
    ),
    "a-component-assigned-under-another-name": (
        (
            "function PanelItem({ url }: { url: string }) { apiFetch(url); return null; }\n"
            "function Panel() { return null; }\nPanel.Item = PanelItem;\n"
            'export const A = () => <><PanelItem url="/b" /><Panel.Item url="/a" /></>;\n'
        ),
        _gets("/b"),
        [5],
    ),
    "a-member-given-from-a-member": (
        (
            "function Item({ url }: { url: string }) { apiFetch(url); return null; }\n"
            "function Panel() { return null; }\nfunction Menu() { return null; }\n"
            "Panel.Item = Item;\nMenu.Item = Panel.Item;\n"
            'export const A = () => <><Item url="/b" /><Menu.Item url="/a" /></>;\n'
        ),
        _gets("/b"),
        [7],
    ),
    "members-given-calls-on-each-other": (
        (
            'import { load, merge, bind } from "./util";\n'
            "function Item({ url }: { url: string }) { apiFetch(url); return null; }\n"
            "export const routes = [{ view: Item }];\n"
            + "".join(
                f"export const c{i}: any = {{}};\nc{i}.data = merge(c{i}.opts, c{i}.data);\n"
                f"c{i}.model = load(c{i}.data, c{i}.model);\nc{i}.view = bind(c{i}.model, c{i}.data);\n"
                f"c{i}.opts = merge(c{i}.view, c{i}.opts);\nc{i}.view();\n"
                for i in range(20)
            )
            + 'export const A = () => <Item url="/a" />;\n'
        ),
        _gets("/a"),
        list(range(10, 130, 6)),
    ),
    "a-member-first-asked-at-the-depth-limit": (
        (
            "function Item({ url }: { url: string }) { apiFetch(url); return null; }\n"
            "function Row() { return null; }\nfunction Menu() { return null; }\nfunction List() { return null; }\n"
            "const V: any = {};\nexport const t = { view: Item };\nMenu.Item = wrap(Item);\nList.Item = Row;\n"
            "const k0 = Menu.Item;\nconst k1 = k0;\nV.view = k1;\n"
            'export const A = () => <>\n<V.view url="/v" />\n<Item url="/b" />\n<Menu.Item url="/a" />\n'
            '<List.Item url="/l" />\n</>;\n'
        ),
        _gets("/b"),
        [14, 16, 17],
    ),
    "a-member-named-as-an-unrelated-component": (
        (
            "function MenuItem() { return null; }\nfunction Item({ url }: { url: string }) { apiFetch(url); return null; }\n"
            "function Menu() { return null; }\nMenu.Item = MenuItem;\n"
            'export const A = () => <><Item url="/b" /><Menu.Item url="/a" /></>;\n'
        ),
        _gets("/b"),
        [],
    ),
}


@pytest.mark.parametrize(("use", "rows", "unread"), _PROVEN_OR_KEPT.values(), ids=_PROVEN_OR_KEPT)
def test_prop_flow_leaves_a_site_out_only_on_a_proven_value(
    scan_tree: Callable[..., Scan], use: str, rows: list[tuple[str, str]], unread: list[int]
) -> None:
    assert _prop_scan(scan_tree, use) == (rows, unread)


_FOLDERS = (
    "function Folder({ url, nested, prefetch }: { url: string; nested?: boolean; prefetch?: boolean }) {\n"
    "  if (prefetch) apiFetch(url);\n"
    '  return <Folder url="/folders/children" nested prefetch={!nested} />;\n}\n'
    'export const A = () => <Folder url="/folders" prefetch />;\n'
)
_STEPS = (
    "function Step({ url, level, last }: { url: string; level: number; last: boolean }) {\n"
    '  if (last) apiFetch(url, { method: "POST" });\n'
    '  return level < 3 ? <Step url="/step/next" level={level + 1} last={level === 2} /> : null;\n}\n'
    'export const A = () => <Step url="/step" level={0} last={false} />;\n'
)
# (module, rows, lines named as unread)
_NEVER_DROPPED: dict[str, tuple[str, list[tuple[str, str]], list[int]]] = {
    "a-component-that-renders-itself": (_FOLDERS, _gets("/folders", "/folders/children"), []),
    "a-component-that-renders-itself-to-the-last": (_STEPS, [("POST", "/step/next")], []),
    "an-object-given-defaults": (
        (
            "declare const _: any;\nfunction useGet(url: string, options?: { enabled?: boolean }) {\n"
            "  _.defaults(options, { enabled: true });\n  if (options.enabled) apiFetch(url);\n}\n"
            'useGet("/a");\nuseGet("/b", { enabled: true });\n'
        ),
        _gets("/a"),
        [8],
    ),
    "an-object-extended-with-the-argument": (
        (
            "declare const $: any;\nfunction useGet(url: string, options: { v2?: boolean }) {\n"
            "  const o = { v2: false };\n  $.extend(o, options);\n  return apiFetch(o.v2 ? `/v2${url}` : url);\n}\n"
            'useGet("/a", { v2: true });\n'
        ),
        _gets("/a", "/v2/a"),
        [],
    ),
}


@pytest.mark.parametrize(("use", "rows", "unread"), _NEVER_DROPPED.values(), ids=_NEVER_DROPPED)
def test_prop_flow_drops_no_row_on_a_test_it_does_not_decide(
    scan_tree: Callable[..., Scan], use: str, rows: list[tuple[str, str]], unread: list[int]
) -> None:
    assert _prop_scan(scan_tree, use) == (rows, unread)


_TWO_CALLERS = 'useGet("/a", true, "x");\nuseGet("/b", false, "y");\n'
_UNDECIDED: tuple[list[tuple[str, str]], list[int]] = ([], [4, 5])
# A condition of `useGet(url, on, kind)` above its request: (condition, (rows, lines named as unread)).
_CONDITIONS: dict[str, tuple[str, tuple[list[tuple[str, str]], list[int]]]] = {
    "the-name": ("on", (_gets("/a"), [])),
    "negated": ("!on", (_gets("/b"), [])),
    "equal": ('kind === "x"', (_gets("/a"), [])),
    "literal-first": ('"x" === kind', (_gets("/a"), [])),
    "not-equal": ('kind !== "x"', (_gets("/b"), [])),
    "and": ('on && kind === "x"', (_gets("/a"), [])),
    "or": ('!on || kind === "x"', (_gets("/a", "/b"), [])),
    "in-parentheses": ("(on)!", (_gets("/a"), [])),
    "loose-equality": ('kind == "x"', _UNDECIDED),
    "a-negated-comparison": ('!(kind === "x")', _UNDECIDED),
    "negated-twice": ("!!on", _UNDECIDED),
    "a-member": ("kind.length > 0", _UNDECIDED),
    "a-call": ('["x"].includes(kind)', _UNDECIDED),
    "against-a-template": ("kind === `x${1}`", _UNDECIDED),
}
_PLACES = {
    "if": "if ({0}) apiFetch(url);",
    "early-return": "if ({0}) {{}} else return;\n apiFetch(url);",
    "ternary": "return ({0}) ? apiFetch(url) : null;",
    "and": "return ({0}) && apiFetch(url);",
}


@pytest.mark.parametrize("place", _PLACES.values(), ids=_PLACES)
@pytest.mark.parametrize(("condition", "expected"), _CONDITIONS.values(), ids=_CONDITIONS)
def test_prop_flow_decides_a_closed_set_of_conditions(
    scan_tree: Callable[..., Scan], condition: str, expected: tuple[list[tuple[str, str]], list[int]], place: str
) -> None:
    body = " ".join(place.format(condition).split("\n"))
    use = f"function useGet(url: string, on: boolean, kind: string) {{\n  {body} }}\n{_TWO_CALLERS}"
    assert _prop_scan(scan_tree, use) == expected


_LIST = "function List({ url, on }: { url: string; on?: boolean }) { if (on) apiFetch(url); return null; }\n"
_HOOK = "function useGet({ url, on }: { url: string; on?: boolean }) { if (on) apiFetch(url); }\n"
# What a site writes for the name `on` that the parameter list takes apart: (module, rows, lines named as unread).
_SITE_VALUES: dict[str, tuple[str, list[tuple[str, str]], list[int]]] = {
    "object-literals": (
        _HOOK + 'useGet({ url: "/a", on: true });\nuseGet({ url: "/b", on: false });\n',
        _gets("/a"),
        [],
    ),
    "left-out": (_HOOK + 'useGet({ url: "/a", on: true });\nuseGet({ url: "/b" });\n', _gets("/a"), []),
    "a-renamed-name": (
        (
            "function useGet({ url, on: ready }: { url: string; on?: boolean }) { if (ready) apiFetch(url); }\n"
            'useGet({ url: "/a", on: true });\nuseGet({ url: "/b", on: false });\n'
        ),
        _gets("/a"),
        [],
    ),
    "a-spread": (_HOOK + 'declare const more: any;\nuseGet({ url: "/a", on: false, ...more });\n', [], [4]),
    "a-computed-key": (_HOOK + 'declare const k: string;\nuseGet({ url: "/a", on: false, [k]: true });\n', [], [4]),
    "a-shorthand-of-a-const": (_HOOK + 'const on = false;\nuseGet({ url: "/a", on });\n', [], [4]),
    "a-member-of-a-const-by-its-name": (
        _HOOK + 'const F = { off: false };\nuseGet({ url: "/a", on: F["off"] });\n',
        [],
        [4],
    ),
    "a-ternary-of-written-values": (_HOOK + 'useGet({ url: "/a", on: 1 ? false : true });\n', [], [3]),
    "a-site-left-out-beside-one-that-passes-no-url": (
        (
            "function useGet(on: boolean, url?: string) { if (on) apiFetch(url!); }\n"
            'useGet(false, "/a");\nuseGet(true);\n'
        ),
        [],
        [],
    ),
    "a-const": (_HOOK + 'const OFF = false;\nuseGet({ url: "/a", on: OFF });\n', [], [4]),
    "a-const-object": (_HOOK + 'const O = { url: "/a", on: false };\nuseGet(O);\n', [], [4]),
    "a-value-of-the-run": (_HOOK + 'declare const q: boolean;\nuseGet({ url: "/a", on: q });\n', _gets("/a"), []),
    "attributes": (
        _LIST + 'export const A = () => <><List url="/a" on /><List url="/b" on={false} /></>;\n',
        _gets("/a"),
        [],
    ),
    "an-attribute-left-out": (
        _LIST + 'export const A = () => <><List url="/a" on={true} /><List url="/b" /></>;\n',
        _gets("/a"),
        [],
    ),
    "a-spread-attribute": (
        _LIST + 'declare const p: any;\nexport const A = () => <List url="/a" on={false} {...p} />;\n',
        [],
        [4],
    ),
    "a-name-assigned-in-the-body": (
        'function useGet(url: string, on: boolean) {\n  on = true; if (on) apiFetch(url); }\nuseGet("/a", false);\n',
        [],
        [4],
    ),
    "a-name-nested-in-the-parameter": (
        (
            "function useGet(url: string, { o: { on } }: { o: { on: boolean } }) { if (on) apiFetch(url); }\n"
            'useGet("/a", { o: { on: false } });\n'
        ),
        [],
        [3],
    ),
    "a-const-of-the-name": (
        (
            "function useGet(url: string, on: boolean) { const ready = on; if (ready) apiFetch(url); }\n"
            'useGet("/a", false);\n'
        ),
        [],
        [3],
    ),
    "a-default-of-a-const-pattern": (
        (
            "function useGet(url: string, o: { on?: boolean }) { const { on = false } = o; if (on) apiFetch(url); }\n"
            'declare const q: any;\nuseGet("/a", q);\nuseGet("/b", {});\n'
        ),
        _gets("/a"),
        [5],
    ),
    "a-number-compared": (
        (
            "function useGet(url: string, page: number) { if (page === 2) apiFetch(url); }\n"
            'useGet("/a", 2);\nuseGet("/b", 3);\n'
        ),
        _gets("/a"),
        [],
    ),
    "a-null-compared": (
        (
            "function useGet(url: string, id?: string | null) { if (id !== null) apiFetch(url); }\n"
            'useGet("/a", null);\nuseGet("/b", "1");\nuseGet("/c");\n'
        ),
        _gets("/b", "/c"),
        [],
    ),
    "a-case-that-is-no-literal": (
        (
            "const ON = 'x';\nfunction useGet(url: string, kind: string) { switch (kind) { case ON: apiFetch(url); } }\n"
            'useGet("/a", "y");\n'
        ),
        [],
        [4],
    ),
    "a-test-inside-the-site-s-own-function": (
        (
            "function useWalk(url: string, on: boolean) {\n  if (on) apiFetch(url);\n"
            '  useWalk("/in", false); }\nuseWalk("/a", false);\n'
        ),
        [],
        [4],
    ),
}


@pytest.mark.parametrize(("use", "rows", "unread"), _SITE_VALUES.values(), ids=_SITE_VALUES)
def test_prop_flow_decides_only_on_what_a_site_writes_there(
    scan_tree: Callable[..., Scan], use: str, rows: list[tuple[str, str]], unread: list[int]
) -> None:
    assert _prop_scan(scan_tree, use) == (rows, unread)


def _helper_uses(scan_tree: Callable[..., Scan], files: Mapping[str, str]) -> Scan:
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="apiFetch", url_arg=0, init_arg=1)
    tree = {
        "tsconfig.json": TSCONFIG,
        "lib/api.ts": "export function apiFetch(path: string, init?: RequestInit) { return fetch(path, init); }\n",
        **files,
    }
    return scan_tree(tree, replace(FRONTEND, clients=(FETCH_SPEC, client)))


def _use(body: str) -> dict[str, str]:
    return {"lib/use.ts": f'import {{ apiFetch }} from "./api";\n{body}\n'}


_DOWNLOAD = "function download(url: string) { return apiFetch(url); }\n"
_DOWNLOAD_DEFAULTED = 'function download(url = "/d") { return apiFetch(url); }\n'
_ONE_OF_TWO = 'function pathOf(kind: string) { if (kind === "daily") return "/b"; else return "/c"; }\n'
_CLIENT_DEFAULTED = 'export function apiFetch(path = "/x", init?: RequestInit) { return fetch(path, init); }\n'

# (the files beside the client, the URLs listed): every use of the helper is a call whose URL is read
_HELPERS_WHOSE_CALLS_ARE_ALL_READ: dict[str, tuple[dict[str, str], list[str]]] = {
    "a-function": (_use(_DOWNLOAD + 'export const report = () => download("/report");'), ["/report"]),
    "a-const-arrow": (_use('const download = (url: string) => apiFetch(url);\ndownload("/a");'), ["/a"]),
    "a-const-function": (
        _use('const download = async function (url: string) { return await apiFetch(url); };\ndownload("/a");'),
        ["/a"],
    ),
    "a-helper-of-a-function": (
        _use('export function go() { const send = (url: string) => apiFetch(url); return send("/a"); }'),
        ["/a"],
    ),
    "calls-through-what-changes-no-value": (
        _use(_DOWNLOAD + 'download?.("/a"); (download)("/b"); download!("/c"); (download as any)("/d");'),
        ["/a", "/b", "/c", "/d"],
    ),
    "a-template": (_use(_DOWNLOAD + "declare const id: string;\ndownload(`/a/${id}`);"), ["/a/{param:id}"]),
    "a-choice": (_use(_DOWNLOAD + 'declare const all: boolean;\ndownload(all ? "/a" : "/b");'), ["/a", "/b"]),
    "an-imported-const": (
        {
            "lib/paths.ts": 'export const EXPORT = "/a";\n',
            "lib/use.ts": f'import {{ apiFetch }} from "./api";\nimport {{ EXPORT }} from "./paths";\n'
            f"{_DOWNLOAD}download(EXPORT);\n",
        },
        ["/a"],
    ),
    "a-default-for-a-call-that-passes-none": (
        _use('function download(url = "/d") { return apiFetch(url); }\ndownload(); download("/a");'),
        ["/a", "/d"],
    ),
    "arguments-written-out-to-a-default": (
        _use(
            _DOWNLOAD_DEFAULTED + "declare const id: string;\ndeclare const all: boolean;\n"
            'download(); download("/a"); download(`/b/${id}`); download("/c/" + id);\n'
            'download(all ? "/e" : ("/f" as string));'
        ),
        ["/a", "/b/{param:id}", "/c/{param:id}", "/d", "/e", "/f"],
    ),
    "a-result-to-a-parameter-with-no-default": (
        _use(_DOWNLOAD + _ONE_OF_TWO + "export const open = (kind: string) => download(pathOf(kind));"),
        ["/b", "/c"],
    ),
    "a-name-another-scope-takes": (
        _use(_DOWNLOAD + 'download("/a");\nexport const size = (download: string) => download.length;'),
        ["/a"],
    ),
    "a-javascript-module-outside-the-project": (
        {
            "tsconfig.json": json.dumps({"include": ["lib/**/*.ts"]}),
            "scripts/use.js": (
                'import { apiFetch } from "../lib/api";\nfunction download(url) { return apiFetch(url); }\ndownload("/a");\n'
            ),
        },
        ["/a"],
    ),
}


@pytest.mark.parametrize(
    ("files", "urls"), _HELPERS_WHOSE_CALLS_ARE_ALL_READ.values(), ids=_HELPERS_WHOSE_CALLS_ARE_ALL_READ
)
def test_a_helper_whose_calls_are_all_read_is_no_unread_path(
    scan_tree: Callable[..., Scan], files: dict[str, str], urls: list[str]
) -> None:
    scan = _helper_uses(scan_tree, files)
    assert sorted(render(u) for c in scan.calls for u in c["urls"]) == urls, scan.problems
    assert not scan.kinds("unresolved_frontend_path"), scan.problems


def _called_and(body: str, helper: str = _DOWNLOAD) -> dict[str, str]:
    return _use(f'{helper}download("/a");\n{body}')


def _exported(helper: str, other: str = "") -> dict[str, str]:
    files = _use(f'{helper}download("/a");')
    return files | {"lib/other.ts": other + "\n"} if other else files


# The files beside the client, of a helper with a use that is not a call with a URL that is read. `/a` is listed by each.
_HELPERS_THAT_MAY_SEND_MORE: dict[str, dict[str, str]] = {
    "handed-on": _called_and("declare const all: string[];\nall.forEach(download);"),
    "a-handler": _called_and("window.onhashchange = download as any;"),
    "stored": _called_and("export const actions = { download };"),
    "renamed": _called_and("const again = download;\nagain(location.hash);"),
    "returned": _use(
        'export function make() { function download(url: string) { return apiFetch(url); }\ndownload("/a");\n'
        "return download; }"
    ),
    "call": _called_and("download.call(null, location.hash);"),
    "apply": _called_and("download.apply(null, [location.hash]);"),
    "bind": _called_and("download.bind(null)(location.hash);"),
    "a-computed-member": _called_and('download["call"](null, location.hash);'),
    "new": _called_and("new (download as any)(location.hash);"),
    "a-tag": _called_and("download`/b`;"),
    "spread-arguments": _called_and("declare const args: [string];\ndownload(...args);"),
    "arguments": _called_and(
        "", "function download(url: string) { const all = arguments; all[0] = location.hash; return apiFetch(url); }\n"
    ),
    "direct-eval": _called_and('eval("download(location.hash)");'),
    "a-value-not-read": _called_and("download(location.hash);"),
    "a-parameter-of-the-caller": _called_and("export const run = (path: string) => download(path);"),
    "no-argument": _called_and("(download as any)();"),
    "undefined": _called_and("download(undefined as any);"),
    "a-call-of-itself": _called_and(
        "", "function download(url: string): any { apiFetch(url); return download(url + location.hash); }\n"
    ),
    "a-component-prop": {
        "lib/use.tsx": f'import {{ apiFetch }} from "./api";\n{_DOWNLOAD}download("/a");\n'
        "export const A = () => <button onClick={download as any} />;\n"
    },
    "exported": _exported("export " + _DOWNLOAD),
    "an-exported-const": _exported("export const download = (url: string) => apiFetch(url);\n"),
    "exported-by-name": _exported(_DOWNLOAD + "export { download };\n"),
    "exported-under-another-name": _exported(_DOWNLOAD + "export { download as send };\n"),
    "the-default-export": _exported(_DOWNLOAD + "export default download;\n"),
    "a-default-function": _exported("export default " + _DOWNLOAD),
    "a-commonjs-export": _exported(_DOWNLOAD + "declare const module: any;\nmodule.exports = { download };\n"),
    "a-member-of-a-namespace": _use("export namespace files {\nexport " + _DOWNLOAD + 'download("/a");\n}\n'),
    "read-through-a-namespace": _exported(
        "export " + _DOWNLOAD,
        'import * as use from "./use";\ndeclare const key: "download";\nuse[key](location.hash);',
    ),
    "re-exported-by-a-star": _exported("export " + _DOWNLOAD, 'export * from "./use";'),
    "imported-dynamically": _exported(
        "export " + _DOWNLOAD, 'export const run = () => import("./use").then((m) => m.download(location.hash));'
    ),
    "a-script-every-script-sees": {
        "lib/use.js": 'function download(url) { return fetch(url); }\ndownload("/a");\n',
        "lib/other.js": "window.onhashchange = download;\n",
    },
    "overloaded": _called_and(
        "",
        "function download(url: string): Promise<Response>;\nfunction download(url: any) { return apiFetch(url); }\n",
    ),
    "a-name-a-type-declares-first": _called_and(
        "declare const all: string[];\nall.forEach(download);",
        "interface download {}\nconst download = (url: string) => apiFetch(url);\n",
    ),
    "kept-by-a-hook": {
        "lib/use.ts": 'import { useCallback } from "react";\nimport { apiFetch } from "./api";\n'
        "export function useSend() { const download = useCallback((url: string) => apiFetch(url), []);\n"
        'return download("/a"); }\n'
    },
    # An argument that may be `undefined` sends the default, which no row names where the call passes one.
    "a-default-and-a-function-that-may-not-return": _called_and(
        'function pathOf(kind: string) { if (kind === "daily") return "/b"; }\n'
        "export const open = (kind: string) => download(pathOf(kind));",
        _DOWNLOAD_DEFAULTED,
    ),
    "a-default-and-an-optional-object": _called_and(
        'declare const all: boolean;\nconst o = all ? { p: "/b" } : undefined;\ndownload(o?.p);', _DOWNLOAD_DEFAULTED
    ),
    "a-default-and-a-bare-return": _called_and(
        'function pathOf(kind: string) { if (kind !== "daily") return; return "/b"; }\n'
        "export const open = (kind: string) => download(pathOf(kind));",
        _DOWNLOAD_DEFAULTED,
    ),
    "a-default-and-a-switch-with-no-default": _called_and(
        'function pathOf(kind: string) { switch (kind) { case "daily": return "/b"; } }\n'
        "export const open = (kind: string) => download(pathOf(kind));",
        _DOWNLOAD_DEFAULTED,
    ),
    "a-default-and-a-method-that-may-not-return": _called_and(
        'const paths = { of(kind: string) { if (kind === "daily") return "/b"; } };\n'
        "export const open = (kind: string) => download(paths.of(kind));",
        _DOWNLOAD_DEFAULTED,
    ),
    "a-default-and-a-result-held-in-a-const": _called_and(
        'function pathOf(kind: string) { if (kind === "daily") return "/b"; }\n'
        "export const open = (kind: string) => { const path = pathOf(kind); return download(path); };",
        _DOWNLOAD_DEFAULTED,
    ),
    "a-default-and-a-choice-of-which-one-side-may-be-nothing": _called_and(
        'function pathOf(kind: string) { if (kind === "daily") return "/b"; }\n'
        'export const open = (kind: string) => download(kind ? "/c" : pathOf(kind));',
        _DOWNLOAD_DEFAULTED,
    ),
    "a-default-of-the-clients-own": _called_and(
        'function pathOf(kind: string) { if (kind === "daily") return "/b"; }\n'
        "export const open = (kind: string) => download(pathOf(kind));"
    )
    | {"lib/api.ts": _CLIENT_DEFAULTED},
    "a-default-and-a-function-that-always-returns": _called_and(
        _ONE_OF_TWO + "export const open = (kind: string) => download(pathOf(kind));", _DOWNLOAD_DEFAULTED
    ),
    "a-member-of-a-parameter": _use(
        'function download(o: { url: string }) { return apiFetch(o.url); }\ndownload({ url: "/a" });'
    ),
    "a-destructured-parameter": _use(
        'function download({ url }: { url: string }) { return apiFetch(url); }\ndownload({ url: "/a" });'
    ),
}


@pytest.mark.parametrize("files", _HELPERS_THAT_MAY_SEND_MORE.values(), ids=_HELPERS_THAT_MAY_SEND_MORE)
def test_a_helper_that_may_send_more_stays_an_unread_path(
    scan_tree: Callable[..., Scan], files: dict[str, str]
) -> None:
    scan = _helper_uses(scan_tree, files)
    assert "/a" in [render(u) for c in scan.calls for u in c["urls"]], scan.problems
    helpers = [p for p in scan.kinds("unresolved_frontend_path") if str(p.file).startswith("frontend/lib/use")]
    assert len(helpers) == 1, scan.problems


@pytest.mark.parametrize(
    "reference",
    [
        'types="vite/client"',
        'path="../node_modules/vite/client.d.ts"',
        'path="../vendor/node_modules/vite/client.d.ts"',
    ],
    ids=["types", "path", "path-into-another-folder"],
)
def test_an_installed_package_changes_no_answer(scan_tree: Callable[..., Scan], reference: str) -> None:
    tree = base_tree(
        **{
            "app/env.d.ts": f"/// <reference {reference} />\n",
            "app/use.ts": 'import { apiFetch } from "../lib/api";\nexport const go = () => apiFetch(VITE_BASE);\n',
        }
    )
    installed = tree | {
        "node_modules/vite/package.json": '{"name":"vite","version":"1.0.0"}\n',
        "node_modules/vite/client.d.ts": 'declare const VITE_BASE = "/items";\n',
        "vendor/node_modules/vite/client.d.ts": 'declare const VITE_BASE = "/items";\n',
    }
    without, with_it = scan_tree(tree), scan_tree(installed)
    assert with_it.calls == without.calls
    assert [str(p) for p in with_it.problems] == [str(p) for p in without.problems]


# Clients `api(url, init)`, or with the parameters written, that send one request: whatever else takes the URL is no
# sender spelled out, so `api('/a')` and `api('/b', { method: 'DELETE' })` keep their methods.
def _sender_client(body: str, head: str = "", parameters: str = "url, init = {}") -> str:
    return f"{head}\nexport async function api({parameters}) {{\n{body}\n}}\n"


_REQUEST = "return fetch(url, init);"
_JQUERY = "import $ from 'jquery';"
_AXIOS_DEFAULT = "import axios from 'axios';"
_DEDUPE = (
    "const pending = new Map();\n"
    "const dedupe = (key, run) => { if (!pending.has(key)) pending.set(key, run().finally(() => pending.delete(key))); "
    "return pending.get(key); };"
)
_TIMED = (
    "function timed(init) { const c = new AbortController(); const t = setTimeout(() => c.abort(), 5000);\n"
    "  return { opts: { ...init, signal: c.signal }, done: () => clearTimeout(t) }; }"
)
_PREPARE_PAIR = "function prepare(init) { const c = new AbortController(); return [{ ...init }, () => c.abort()]; }"
_PREPARE = "async function prepare(init) { return { ...init, headers: await headers() }; }"


def _deletes(made: str, head: str) -> str:
    return _sender_client(f"store.delete(url);\n{_REQUEST}", f"{head}\nconst store = {made};")


def _sends(body: str, head: str = "") -> str:
    return _sender_client("return send(url, init);", f"{head}\nfunction send(u, o) {{\n{body}\n}}")


def _guarded(guard: str, head: str = "") -> str:
    return _sender_client(f"if ({guard}) return got.get(url);\n{_REQUEST}", f"import got from 'got';\n{head}")


_POSTED = "return fetch(u, { method: 'POST', body: o.body });"
_BY_METHOD = f"if (o.method === 'POST') {_POSTED}\nreturn fetch(u, o);"
_WRITES = "const WRITES = new Set(['POST', 'PUT']);"


ONE_SENDER = {
    "a-react-effect": _sender_client(
        "const [data, set] = useState();\n"
        "useEffect(() => { fetch(url, init).then((r) => r.json()).then(set); }, [url]);\n"
        "return data;",
        "import { useEffect, useState } from 'react';",
    ),
    "ofetch-with-a-hook": _sender_client(
        "return ofetch(url, { ...init, onRequest({ options }) { options.headers = {}; } });",
        "import { ofetch } from 'ofetch';",
    ),
    "sentry-and-a-rethrow": _sender_client(
        "try { return await fetch(url, init); }\n"
        "catch (e) { Sentry.captureException(e, { extra: { url } }); throw e; }",
        "import * as Sentry from '@sentry/browser';",
    ),
    "a-report-after-an-abort-controller": _sender_client(
        "const c = new AbortController();\n"
        "try { return await fetch(url, { ...init, signal: c.signal }); }\n"
        "catch (e) { report(e, { url, method: init.method }); throw e; }",
        "import report from 'report';",
    ),
    "args-with-the-method-read": _sender_client(
        "const method = (args[1]?.method || 'GET').toUpperCase();\nconsole.log(method);\nreturn fetch(...args);",
        parameters="...args",
    ),
    "a-retry-that-gives-the-url": _sender_client(
        "return pRetry(async () => { const r = await fetch(url, init); return { url, data: await r.json() }; });",
        "import pRetry from 'p-retry';",
    ),
    "logged": _sender_client(
        "console.log(url);\nlog.info({ url, method: 'POST' });\nlog.debug(url, init);\n" + _REQUEST,
        "import log from 'log';",
    ),
    "a-deduped-request": _sender_client("return dedupe(url, () => fetch(url, init));", _DEDUPE),
    "a-timeout-with-a-done": _sender_client(
        "const { opts, done } = timed(init);\nreturn fetch(url, opts).finally(done);", _TIMED
    ),
    "a-timeout-as-a-pair": _sender_client(
        "const [opts, cancel] = prepare(init);\nreturn fetch(url, opts).finally(cancel);", _PREPARE_PAIR
    ),
    "a-timeout-awaited": _sender_client("const opts = await prepare(init);\nreturn fetch(url, opts);", _PREPARE),
    "a-timeout-then": _sender_client("return prepare(init).then((opts) => fetch(url, opts));", _PREPARE),
    "a-refresh-and-retry": _sender_client(
        "const request = (o) => fetch(url, o);\nconst r = await request(init);\nif (r.status !== 401) return r;\n"
        "await refresh();\nreturn request({ ...init, headers: { a: '1' } });",
        "import { refresh } from 'auth';",
    ),
    "a-copy-assigned-onto-and-handed-on": _sender_client(
        "const o = { headers: {} };\nObject.assign(o, init);\nreturn fetch(url, auth(o));", "import auth from 'auth';"
    ),
    "a-method-written-and-handed-on": _sender_client(
        "const o = {};\no.method = init.method || 'GET';\nreturn fetch(url, auth(o));", "import auth from 'auth';"
    ),
    "an-xhr-that-follows-the-caller": _sender_client(
        "if (init.onprogress) { const x = new XMLHttpRequest(); x.open(init.method || 'GET', url); x.send(); }\n"
        + _REQUEST
    ),
    "an-xhr-of-the-window-beside-the-request": _sender_client(
        "if (window.old) { const x = new window.XMLHttpRequest(); x.open(init.method || 'GET', url); return x; }\n"
        + _REQUEST
    ),
    "a-delete-of-a-map": _deletes("new Map()", ""),
    "a-delete-of-a-svelte-map": _deletes("new SvelteMap()", "import { SvelteMap } from 'svelte/reactivity';"),
    "a-delete-of-a-quick-lru": _deletes("new QuickLRU({ maxSize: 9 })", "import QuickLRU from 'quick-lru';"),
    "a-delete-of-a-keyv": _deletes("new Keyv()", "import Keyv from 'keyv';"),
    "a-delete-of-an-expiry-map": _deletes("new ExpiryMap(9)", "import ExpiryMap from 'expiry-map';"),
    "a-map-named-client": _sender_client("client.delete(url);\n" + _REQUEST, "const client = new Map();"),
    "a-class-field-named-request": _sender_client(
        "store.drop(url);\nstore.request.delete(url);\n" + _REQUEST,
        "class Store { request = new Map(); drop(u) { this.request.delete(u); } }\nconst store = new Store();",
    ),
    "clients-of-caches": _sender_client(
        "cacheClient.delete(url);\nredisClient.put(url, 1);\n" + _REQUEST,
        "import { cacheClient, redisClient } from './stores.js';",
    ),
    "the-cache-api": _sender_client(
        "const c = await caches.open('v1');\nconst r = await fetch(url, init);\nc.put(url, r.clone());\nreturn r;"
    ),
    "search-params": _sender_client(
        "const u = new URL(url, location.origin);\nu.searchParams.delete(url);\n" + _REQUEST
    ),
    "calls-of-a-package-that-is-no-http-library": _sender_client(
        "if (!navigator.onLine) { queue.push(url); sdk.dispatch(url); sdk.put(url); return; }\n" + _REQUEST,
        "import sdk from 'sdk';\nconst queue = [];",
    ),
    "the-url-in-another-requests-body": _sender_client(
        "axios.post('/log', { url });\nnavigator.sendBeacon('/log', url);\n" + _REQUEST, _AXIOS_DEFAULT
    ),
    "the-url-in-a-query-or-before-more-path": _sender_client(
        "navigator.sendBeacon('/log?u=' + encodeURIComponent(url));\n"
        "axios.post(`/api/revalidate?path=${encodeURI(url)}`);\naxios.post('/audit?' + new URLSearchParams({ url }));\n"
        "axios.post(`/audit/${url}/seen`);\naxios.delete(hash(url));\n" + _REQUEST,
        _AXIOS_DEFAULT + "\nimport { hash } from 'hash';",
    ),
    "a-key-of-the-url": _sender_client(
        "const key = JSON.stringify({ url, method: 'GET' });\nreturn dedupe(key, () => fetch(url, init));", _DEDUPE
    ),
    "objects-of-a-url": _sender_client(
        "const r = await fetch(url, init);\nconst body = await r.text();\n"
        "if (!r.ok) throw new ApiError({ url, method: 'GET' });\n"
        "onDone({ url, body });\nworker.postMessage({ url, body: init.body });\n"
        "dispatch({ url, method: 'GET', ...init });\nreturn { url, body };",
        "import { ApiError, onDone, worker, dispatch } from 'app';",
    ),
    "a-preflight-helper": _sender_client(
        "await check(url);\n" + _REQUEST, "const check = (u) => fetch(u, { method: 'HEAD' });"
    ),
    "a-helper-that-recases-the-method": _sender_client(
        "return send(url, init);",
        "const send = (u, o) => fetch(u, { ...o, method: (o.method || 'GET').toUpperCase() });",
    ),
    "helpers-that-hand-the-url-round": _sender_client(
        "return first(url, init);",
        "const first = (u, o) => (o.again ? second(u, o) : fetch(u, o));\nconst second = (u, o) => first(u, o);",
    ),
    "jquery-settings-that-carry-the-init": _sender_client(
        "if (window.a) return $.ajax({ url, ...init });\nif (window.b) return $.ajax(url, init);\n"
        "if (window.c) return $.ajax($.extend({ url }, init));\nif (window.d) return $.post({ url, ...init });\n"
        "return $.ajax({ url, method: 'GET', ...init });",
        _JQUERY,
    ),
    "an-action-of-what-is-no-form": _sender_client(
        "state.action = url;\nmenu.action = url;\n" + _REQUEST, "const state = {};"
    ),
    "a-helper-branch-on-the-method": _sends(_BY_METHOD),
    "a-helper-ternary-on-the-method": _sends(
        "return o.method === 'POST' ? post(u, o.body) : fetch(u, o);",
        "const post = (u, b) => fetch(u, { method: 'POST', body: b });",
    ),
    "a-class-that-picks-by-the-method": _sender_client(
        "return client.request(url, init);",
        "class Client {\n  get(u) { return fetch(u, { method: 'GET' }); }\n"
        "  request(u, o = {}) { if (!o.method || o.method === 'GET') return this.get(u); return fetch(u, o); }\n}\n"
        "const client = new Client();",
    ),
    "a-helper-xhr-by-the-method": _sends(
        "if (o.method === 'POST' && o.onprogress) { const x = new XMLHttpRequest(); x.open('POST', u); return x; }\n"
        "return fetch(u, o);"
    ),
    "a-helper-that-returns-early-by-the-method": _sends(f"if (o.method !== 'POST') return fetch(u, o);\n{_POSTED}"),
    "a-helper-switch-on-the-method": _sends(f"switch (o.method) {{ case 'POST': {_POSTED} }}\nreturn fetch(u, o);"),
    "a-helper-branch-on-a-taken-method": _sends(
        f"const {{ method = 'GET' }} = o;\nif (method === 'POST') {_POSTED}\nreturn fetch(u, o);"
    ),
    "a-helper-branch-on-a-renamed-method": _sends(
        f"const {{ method: m }} = o;\nif (m === 'POST') {_POSTED}\nreturn fetch(u, o);"
    ),
    "a-helper-branch-on-a-held-method": _sends(
        f"const kind = (o.method || 'GET').toUpperCase();\nif (kind === 'POST') {_POSTED}\nreturn fetch(u, o);"
    ),
    "a-helper-branch-on-a-method-by-its-text": _sends(f"if (o['method'] === 'POST') {_POSTED}\nreturn fetch(u, o);"),
    "a-helper-branch-that-asks-about-the-init": _sends(
        "if (isPost(o)) return got.post(u);\nreturn fetch(u, o);",
        "import got from 'got';\nimport { isPost } from 'kinds';",
    ),
    "a-client-guard-of-a-set": _guarded("!WRITES.has(init.method)", _WRITES),
    "a-client-guard-that-asks-about-the-init": _guarded("isGet(init)", "import { isGet } from 'kinds';"),
    "a-client-guard-of-a-list-with-no-method": _guarded("['GET', undefined].includes(init.method)"),
    "a-client-guard-of-a-held-answer": _sender_client(
        "const read = isGet(init);\nif (read) return got.get(url);\n" + _REQUEST,
        "import got from 'got';\nimport { isGet } from 'kinds';",
    ),
    "a-client-switch-on-a-kind-of-the-method": _sender_client(
        "switch (kind(init.method)) { case 'read': return got.get(url); }\n" + _REQUEST,
        "import got from 'got';\nimport { kind } from 'kinds';",
    ),
    "a-client-guard-above-a-helper": _sender_client(
        "if (isGet(init)) return read(url);\n" + _REQUEST,
        "import got from 'got';\nimport { isGet } from 'kinds';\nconst read = (u) => got.get(u);",
    ),
    "analytics-by-a-method": _sender_client(
        "analytics.track({ url, method: 'fetch' });\n" + _REQUEST, "import analytics from 'analytics';"
    ),
    "a-gtag-event": _sender_client("gtag('event', 'share', { url, method: 'copy' });\n" + _REQUEST),
    "a-message-to-navigate": _sender_client("window.postMessage({ url, method: 'navigate' }, '*');\n" + _REQUEST),
    "a-signature": _sender_client(
        "const s = sign({ path: url, method: 'sha256' });\nreturn fetch(url, init);", "import sign from 'sign';"
    ),
    "a-preflight-object": _sender_client(
        "queue.add({ url, method: 'HEAD' });\n" + _REQUEST, "const queue = makeQueue();"
    ),
    "defaults-assigned-the-init": _sender_client(
        "const config = { method: 'get', url };\nObject.assign(config, init);\nreturn axios(config);", _AXIOS_DEFAULT
    ),
    "settings-extended-by-the-init": _sender_client(
        "const s = { url, method: 'GET' };\n$.extend(s, init);\nreturn $.ajax(s);", _JQUERY
    ),
    "settings-given-a-type": _sender_client(
        "const s = { url, type: 'GET' };\nif (init.method) s.type = init.method;\n"
        "if (window.legacy) return $.ajax(s);\n" + _REQUEST,
        _JQUERY,
    ),
    "a-job-given-the-method": _sender_client(
        "const job = { method: 'GET', url };\nif (init.method) job.method = init.method;\nqueue.add(job);\n" + _REQUEST,
        "import queue from 'queue';",
    ),
    "a-job-assigned-onto": _sender_client(
        "const job = { method: 'GET', url };\nObject.assign(job, window.extra);\nqueue.add(job);\n" + _REQUEST,
        "import queue from 'queue';",
    ),
    "a-job-extended": _sender_client(
        "const job = { method: 'GET', url };\n$.extend(job, window.extra);\nqueue.add(job);\n" + _REQUEST,
        _JQUERY + "\nimport queue from 'queue';",
    ),
    "a-job-merged-with-the-init": _sender_client(
        "const job = { method: 'GET', url };\nmerge(job, init);\nqueue.add(job);\n" + _REQUEST,
        "import merge from 'merge';\nimport queue from 'queue';",
    ),
    "an-assign-of-defaults-and-the-init": _sender_client(
        "const o = Object.assign({ url, method: 'GET' }, init);\nreturn fetch(url, o);"
    ),
    "a-merge-of-defaults-and-the-init": _sender_client(
        "const o = merge({ method: 'GET', url }, init);\nreturn fetch(url, o);", "import merge from 'merge';"
    ),
    "a-merge-of-defaults-and-a-copy-of-the-init": _sender_client(
        "const o = merge({ method: 'GET', url }, { ...init });\nreturn fetch(url, o);", "import merge from 'merge';"
    ),
    "a-helper-merge-of-defaults-and-the-init": _sends(
        "queue.add(merge({ method: 'GET', url: u }, o));\nreturn fetch(u, o);",
        "import merge from 'merge';\nimport queue from 'queue';",
    ),
}


@pytest.mark.parametrize("wrapper", ONE_SENDER.values(), ids=ONE_SENDER)
def test_a_use_of_the_url_that_spells_no_sender_keeps_the_callers_method(
    scan_tree: Callable[..., Scan], wrapper: str
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    use = "import { api } from '../lib/api.js';\napi('/a');\napi('/b', { method: 'DELETE', body: 'x' });\n"
    tree = {"lib/api.js": wrapper, "lib/stores.js": "export const cacheClient = new Map();\n", "app/use.js": use}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.js"] == ["GET", "DELETE"], scan.problems


# Clients that hand their URL to a sender spelled out: what such a call sends is not told, and the line of the sender,
# the one marked, is named.
_MARK = "/*sends*/ "
_PUT_HELPER = "const put = (u, o) => " + _MARK + "fetch(u, { ...o, method: 'PUT' });"
_FALLBACK = (
    "const create = (u, o) => " + _MARK + "fetch(u, { ...o, method: 'POST' });\n"
    "async function send(u, o) { const r = await fetch(u, o); if (r.status === 405) return create(u, o); return r; }\n"
)
_XHR_FALLBACK = (
    "function send(u, o) {\n  if (window.old) { const x = new XMLHttpRequest();\n"
    + _MARK
    + "x.open('PUT', u); x.send(); return; }\n  return fetch(u, o);\n}"
)
_ORIGIN = "const API = 'http://localhost:8000';\n"


def _beside(sender: str, head: str = "") -> str:
    return _sender_client(f"if (init.body) return {_MARK}{sender};\n{_REQUEST}", head)


def _xhr(made: str, url: str = "url") -> str:
    opened = f"{_MARK}x.open('PUT', {url}); return x.send(init.body); }}\n"
    return _sender_client(f"if (init.body) {{ const x = new {made}();\n{opened}{_REQUEST}")


SECOND_SENDER = {
    "jquery-post-and-a-fetch": _sender_client(
        f"if (body) return {_MARK}$.post(path, body);\nreturn fetch(path);", _JQUERY, "path, body"
    ),
    "jquery-post-behind-an-unreadable-base": _sender_client(
        f"const u = `${{window.API}}${{path}}`;\nif (body) return {_MARK}$.post(u, body);\nreturn fetch(u);",
        _JQUERY,
        "path, body",
    ),
    "jquery-post-behind-an-origin": _sender_client(
        f"if (body) return {_MARK}$.post(API + path, body);\nreturn fetch(API + path);",
        _JQUERY + _ORIGIN,
        "path, body",
    ),
    "jquery-post-behind-a-path": _sender_client(
        f"if (body) return {_MARK}$.post('/api' + path, body);\nreturn fetch('/api' + path);", _JQUERY, "path, body"
    ),
    "jquery-get": _beside("$.get(url)", _JQUERY),
    "ajax-with-a-type": _beside("$.ajax({ url, type: 'POST', data: init.body })", _JQUERY),
    "ajax-with-settings-second": _beside("$.ajax(url, { method: 'PUT' })", _JQUERY),
    "ajax-with-a-method-after-the-init": _beside("$.ajax({ url, ...init, method: 'POST' })", _JQUERY),
    "ajax-of-a-const": _sender_client(
        f"const o = {{ url, method: 'PUT' }};\nif (init.body) return {_MARK}jQuery.ajax(o);\n" + _REQUEST
    ),
    "a-fallback-two-helpers-down": _sender_client(
        "return logged(url, init);",
        _FALLBACK + "async function logged(u, o) { const r = await send(u, o); return r; }",
    ),
    "a-fallback-two-methods-down": _sender_client(
        "return client.request(url, init);",
        "class Client {\n  request(u, o) { return this.send(u, o); }\n"
        "  async send(u, o) { const r = await fetch(u, o); if (r.status === 405) return this.tunnel(u, o); return r; }\n"
        f"  tunnel(u, o) {{ return {_MARK}fetch(u, {{ ...o, method: 'POST' }}); }}\n}}\nconst client = new Client();",
    ),
    "a-helper-that-calls-one-with-a-method": _sender_client(
        f"return {_MARK}save(url);", _PUT_HELPER + "\nconst save = (u) => put(u);"
    ),
    "a-helper-handed-the-url-behind-an-origin": _sender_client(
        f"return {_MARK}save(API + url);", _ORIGIN + _PUT_HELPER + "\nconst save = (u) => put(u);"
    ),
    "a-helper-handed-the-url-behind-a-path": _sender_client(
        f"return {_MARK}save(`/v2${{url}}`);", _PUT_HELPER + "\nconst save = (u) => put(u);"
    ),
    "an-xhr-fallback": _sender_client("return send(url, init);", _XHR_FALLBACK),
    "an-xhr-fallback-with-arguments": _sender_client("return send(...arguments);", _XHR_FALLBACK),
    "an-xhr-fallback-with-args": _sender_client(f"return {_MARK}send(...args);", _XHR_FALLBACK, "...args"),
    "a-function-handed-to-a-retry": _sender_client(
        f"return {_MARK}withRetry(postJson, url, init);",
        f"const postJson = (u, o) => {_MARK}fetch(u, {{ ...o, method: 'POST' }});\n"
        "const withRetry = (run, ...rest) => run(...rest);",
    ),
    "a-function-handed-to-a-queue": _sender_client(
        "return q.run(put, url, init);", "import q from 'q';\n" + _PUT_HELPER
    ),
    "a-beacon-beside-the-request": _beside("navigator.sendBeacon(url)"),
    "an-xhr-beside-the-request": _xhr("XMLHttpRequest"),
    "an-xhr-of-the-window": _xhr("window.XMLHttpRequest"),
    "an-xhr-behind-an-unreadable-base-and-a-path": _xhr("XMLHttpRequest", "`${window.API}/v1${url}`"),
    "an-xhr-of-a-field": _sender_client(
        "return client.save(url, init);",
        "class Client {\n  save(u, o) {\n    if (o.body) { this.x = new XMLHttpRequest();\n"
        f"      {_MARK}this.x.open('PUT', u); return this.x.send(o.body); }}\n    return fetch(u, o);\n  }}\n}}\n"
        "const client = new Client();",
    ),
    "jquery-post-of-the-window": _beside("window.$.post(url, init.body)"),
    "a-form-made-by-the-window": _sender_client(
        "if (init.body) { const f = window.document.createElement('form');\n"
        f"{_MARK}f.action = url; return f.submit(); }}\n" + _REQUEST
    ),
    "a-made-form": _sender_client(
        "if (init.body) { const f = document.createElement('form');\n"
        f"{_MARK}f.action = url; return f.submit(); }}\n" + _REQUEST
    ),
    "a-form-of-the-document": _sender_client(
        f"if (init.body) {{ {_MARK}document.forms[0].action = url; return; }}\n" + _REQUEST
    ),
    "a-message-with-a-method": _beside(
        "worker.postMessage({ url, method: 'POST' })", "const worker = new Worker('w.js');"
    ),
    "a-constructed-uploader": _beside(
        "new Uploader({ endpoint: url, method: 'POST', body: init.body })", "import Uploader from 'uploader';"
    ),
    "a-request-by-another-name": _beside("request({ uri: url, method: 'POST' })", "import request from 'request';"),
    "a-url-and-a-written-method": _beside("client.match(url, { method: 'POST' })", "import { client } from 'sdk';"),
    "a-verb-of-axios": _beside("axios.put(url, init.body)", _AXIOS_DEFAULT),
    "a-member-named-by-a-text": _beside("axios['put'](url)", _AXIOS_DEFAULT),
    "a-form-post-of-axios": _beside("axios.postForm(url, init.body)", _AXIOS_DEFAULT),
    "a-get-of-axios": _beside("axios.get(url)", _AXIOS_DEFAULT),
    "a-verb-of-ky": _beside("ky.patch(url)", "import ky from 'ky';"),
    "a-verb-of-got": _beside("got.put(url)", "import { got } from 'got';"),
    "a-verb-of-superagent": _beside("superagent.put(url)", "const superagent = require('superagent');"),
    "a-verb-of-umi": _beside("request.post(url)", "import request from 'umi-request';"),
    "a-verb-of-an-axios-instance": _beside("http.put(url)", _AXIOS_DEFAULT + "\nconst http = axios.create();"),
    "a-verb-of-a-ky-extension": _beside("http.put(url)", "import ky from 'ky';\nconst http = ky.extend({});"),
    "a-verb-of-a-umi-extension": _beside(
        "request.put(url)", "import { extend } from 'umi-request';\nconst request = extend({});"
    ),
    "a-verb-of-an-instance-of-another-module": _beside("api.put(url)", "import api from './http.js';"),
    "a-verb-of-an-instance-in-a-field": _sender_client(
        "return client.save(url, init);",
        _AXIOS_DEFAULT + "\nclass Client {\n  http = axios.create();\n"
        f"  save(u, o) {{ if (o.body) return {_MARK}this.http.put(u); return fetch(u, o); }}\n}}\n"
        "const client = new Client();",
    ),
    "a-verb-behind-a-path": _sender_client(
        f"const u = `/v1${{url}}`;\nif (init.body) return {_MARK}axios.put(u);\nreturn fetch(u, init);", _AXIOS_DEFAULT
    ),
    "a-verb-of-a-trimmed-url": _sender_client(
        f"const u = url.replace(/^\\/+/, '');\nif (init.body) return {_MARK}axios.put(u);\n" + _REQUEST, _AXIOS_DEFAULT
    ),
    "a-verb-of-an-encoded-url": _beside("axios.put(window.API + encodeURI(url))", _AXIOS_DEFAULT),
    "a-helper-branch-on-the-body": _sends(f"if (o.body) {_MARK}{_POSTED}\nreturn fetch(u, o);"),
    "a-helper-branch-on-a-held-body": _sends(f"const b = o.body;\nif (b) {_MARK}{_POSTED}\nreturn fetch(u, o);"),
    "a-helper-retry-on-a-held-answer": _sends(
        f"const r = fetch(u, {{ method: o.method }});\nif (r.status === 405) {_MARK}{_POSTED}\nreturn r;"
    ),
    "a-guard-on-the-url": _beside("WRITES.has(url) && got.put(url)", f"import got from 'got';\n{_WRITES}"),
    "a-lower-case-method": _beside("queue.add({ url, method: 'put' })", "import queue from 'queue';"),
    "a-patch-of-a-message": _beside(
        "worker.postMessage({ url, method: 'Patch' })", "const worker = new Worker('w.js');"
    ),
    "an-untouched-job": _sender_client(
        f"const job = {{ url, method: 'PUT' }};\nif (init.body) return {_MARK}queue.add(job);\n{_REQUEST}",
        "import queue from 'queue';",
    ),
    "a-job-beside-a-merge-of-another": _sender_client(
        "const o = merge({ a: 1 }, init);\nconst job = { url, method: 'PUT' };\n"
        f"if (init.body) return {_MARK}queue.add(job);\nreturn fetch(url, o);",
        "import merge from 'merge';\nimport queue from 'queue';",
    ),
}
# The same of clients with no parameter for an init: `api('/a')`, listed `GET` if nothing is told.
SECOND_SENDER_WITHOUT_AN_INIT = {
    "a-save-that-puts": _sender_client(
        f"const save = (u) => superagent.put(u);\nreturn {_MARK}save(url);",
        "import superagent from 'superagent';",
        "url",
    ),
    "a-delete-of-axios": _sender_client(f"return {_MARK}axios.delete(url);", _AXIOS_DEFAULT, "url"),
}


def _second_sender(
    scan_tree: Callable[..., Scan], wrapper: str, use: str, client: ClientSpec, module_path: str = "lib/api.js"
) -> None:
    tree = {
        module_path: wrapper,
        "lib/http.js": f"{_AXIOS_DEFAULT}\nexport default axios.create();\n",
        "app/use.js": use,
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    methods = [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.js"]
    assert methods == ["UNKNOWN"] * len(methods), (methods, scan.problems)
    assert methods, scan.problems
    lines = [n for n, line in enumerate(wrapper.splitlines(), 1) if _MARK in line]
    said = [p.message for p in scan.problems if p.file == "frontend/app/use.js"]
    assert len(said) == len(methods), scan.problems
    assert all(any(f"at frontend/{module_path}:{n}" in message for n in lines) for message in said), said


@pytest.mark.parametrize("wrapper", SECOND_SENDER.values(), ids=SECOND_SENDER)
def test_a_second_sender_of_the_url_makes_the_method_unknown(scan_tree: Callable[..., Scan], wrapper: str) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    use = "import { api } from '../lib/api.js';\napi('/a');\napi('/b', { method: 'DELETE', body: 'x' });\n"
    if "path, body" in wrapper:
        use = "import { api } from '../lib/api.js';\napi('/a');\napi('/b', { x: 1 });\n"
    if "if (init." in wrapper:
        # Only a caller that may reach the sender.
        use = "import { api } from '../lib/api.js';\napi('/b', { method: 'DELETE', body: 'x' });\n"
    _second_sender(scan_tree, wrapper, use, client)


@pytest.mark.parametrize("wrapper", SECOND_SENDER_WITHOUT_AN_INIT.values(), ids=SECOND_SENDER_WITHOUT_AN_INIT)
def test_a_second_sender_in_a_client_with_no_init_makes_the_method_unknown(
    scan_tree: Callable[..., Scan], wrapper: str
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    _second_sender(scan_tree, wrapper, "import { api } from '../lib/api.js';\napi('/a');\n", client)


# A caller that cannot reach the sender keeps its method.
def test_a_second_sender_a_caller_cannot_reach_leaves_its_method(scan_tree: Callable[..., Scan]) -> None:
    wrapper = _beside("axios.put(url, init.body)", _AXIOS_DEFAULT)
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="api", url_arg=0, init_arg=1)
    use = "import { api } from '../lib/api.js';\napi('/a');\napi('/b', { method: 'DELETE' });\n"
    scan = scan_tree({"lib/api.js": wrapper, "app/use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.js"] == ["GET", "DELETE"], scan.problems


@pytest.mark.parametrize(
    ("options", "module", "call", "export"),
    [
        (
            {"kind": "options", "options_arg": 0, "url_property": "url", "method_property": "method"},
            f"export function api(o) {{\n  if (o.body) return {_MARK}axios.post(o.url, o.body);\n  return fetch(o.url, o);\n}}\n",
            "api({ url: '/a', method: 'DELETE', body: 'x' });",
            "api",
        ),
        (
            {"kind": "instance"},
            (
                f"export const api = {{ request: (config) => {{\n  if (config.data) return {_MARK}axios.post(config.url);\n"
                "  return fetch(config.url, config);\n} };\n"
            ),
            "api.request({ url: '/a', method: 'DELETE', data: 'x' });",
            "api",
        ),
    ],
    ids=["options", "instance"],
)
def test_a_second_sender_is_read_for_each_kind_of_client(
    scan_tree: Callable[..., Scan], options: dict[str, Any], module: str, call: str, export: str
) -> None:
    client = ClientSpec(module="frontend/lib/api.js", export=export, **options)
    use = f"import {{ api }} from '../lib/api.js';\n{call}\n"
    _second_sender(scan_tree, "import axios from 'axios';\n" + module, use, client)


@pytest.mark.parametrize(
    ("head", "sends"),
    [
        ("declare const target: HTMLFormElement;", "target.action = url"),
        ("", "(document.querySelector('form') as HTMLFormElement).action = url"),
    ],
    ids=["declared", "asserted"],
)
def test_the_action_of_a_typed_form_makes_the_method_unknown(
    scan_tree: Callable[..., Scan], head: str, sends: str
) -> None:
    module = (
        f"{head}\nexport function api(url: string, init: RequestInit = {{}}) {{\n"
        f"  if (init.body) {{ {_MARK}{sends}; return; }}\n  return fetch(url, init);\n}}\n"
    )
    client = ClientSpec(kind="call", module="frontend/lib/api.ts", export="api", url_arg=0, init_arg=1)
    use = "import { api } from '../lib/api';\napi('/b', { method: 'DELETE', body: 'x' });\n"
    _second_sender(scan_tree, module, use, client, module_path="lib/api.ts")


@pytest.mark.parametrize(
    "made",
    ["constructor(private http: HttpClient) {}", "private http = inject(HttpClient);"],
    ids=["a-constructor-parameter", "injected"],
)
def test_a_verb_of_an_angular_client_makes_the_method_unknown(scan_tree: Callable[..., Scan], made: str) -> None:
    module = (
        "import { inject } from '@angular/core';\nimport { HttpClient } from '@angular/common/http';\n"
        f"export class Api {{\n  {made}\n  remove(url: string) {{ return {_MARK}this.http.delete(url); }}\n}}\n"
    )
    client = ClientSpec(
        kind="method", module="frontend/lib/api.ts", export="Api", member="remove", url_arg=0, init_arg=1
    )
    use = "import { Api } from '../lib/api';\ndeclare const api: Api;\napi.remove('/a');\n"
    scan = scan_tree({"lib/api.ts": module, "app/use.ts": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [c["method"] for c in scan.calls if c["file"] == "frontend/app/use.ts"] == ["UNKNOWN"], scan.problems


# A CommonJS `default` written where it is defined, which no other name of the program declares.
_WRITTEN_SEND = "function (url) { return fetch(url); }"
DEFAULTS_IN_PLACE = {
    "exports-function": f"exports.default = {_WRITTEN_SEND};\n",
    "exports-arrow": "exports.default = (url) => fetch(url);\n",
    "module-exports": f"module.exports.default = {_WRITTEN_SEND};\n",
    "literal-function": f"module.exports = {{ default: {_WRITTEN_SEND} }};\n",
    "literal-method": "module.exports = { default(url) { return fetch(url); } };\n",
    "marked-esm": f'Object.defineProperty(exports, "__esModule", {{ value: true }});\nexports.default = {_WRITTEN_SEND};\n',
}
_DEFAULT_TAKES = {
    "member": '\nrequire("../lib/api.js").default("/api/x");\n',
    "held": 'const m = require("../lib/api.js");\nm.default("/api/x");\n',
    "destructured": 'const { default: send } = require("../lib/api.js");\nsend("/api/x");\n',
}


def _default_client_scan(scan_tree: Callable[..., Scan], api: str, use: str) -> Scan:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="default", url_arg=0, init_arg=1)
    return scan_tree({"lib/api.js": api, "app/use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))


@pytest.mark.parametrize("take", _DEFAULT_TAKES)
@pytest.mark.parametrize("define", DEFAULTS_IN_PLACE)
def test_a_commonjs_default_written_in_place_gives_its_rows(
    scan_tree: Callable[..., Scan], define: str, take: str
) -> None:
    scan = _default_client_scan(scan_tree, DEFAULTS_IN_PLACE[define], _DEFAULT_TAKES[take])
    assert _rows_and_reported_lines(scan) == ([2], [])


@pytest.mark.parametrize(
    "api",
    [
        DEFAULTS_IN_PLACE["exports-function"] + "exports.default = (u) => u;\n",
        DEFAULTS_IN_PLACE["literal-function"] + "module.exports.default = (u) => u;\n",
        "if (window.x) exports.default = (u) => u;\nelse " + DEFAULTS_IN_PLACE["exports-function"],
    ],
)
def test_a_commonjs_default_that_may_not_hold_the_function_is_reported(
    scan_tree: Callable[..., Scan], api: str
) -> None:
    scan = _default_client_scan(scan_tree, api, _DEFAULT_TAKES["member"])
    assert _rows_and_reported_lines(scan) == ([], [2])


_OTHER_MODULES_POSTS = 'exports.s = (u) => fetch(u, { method: "POST" });\nexports.api = { s: exports.s };\n'


@pytest.mark.parametrize(
    "literal",
    [
        'module.exports = { default: require("./b.js").s };\n',
        'const b = require("./b.js");\nmodule.exports = { default: b.api.s };\n',
        'const b = require("./b.js");\nmodule.exports = { get default() { return b.s; } };\n',
    ],
)
def test_a_commonjs_default_holding_another_modules_function_is_reported(
    scan_tree: Callable[..., Scan], literal: str
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="default", url_arg=0, init_arg=1)
    tree = {"lib/api.js": literal, "lib/b.js": _OTHER_MODULES_POSTS, "app/use.js": _DEFAULT_TAKES["member"]}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert _rows_and_reported_lines(scan) == ([], [2])


def test_an_instance_written_in_place_as_a_commonjs_default_gives_its_rows(scan_tree: Callable[..., Scan]) -> None:
    client = ClientSpec(kind="instance", module="frontend/lib/api.js", export="default")
    api = "module.exports = { default: { get(url) { return fetch(url); } } };\n"
    use = 'const m = require("../lib/api.js");\nm.default.get("/api/x");\n'
    scan = scan_tree({"lib/api.js": api, "app/use.js": use}, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert _rows_and_reported_lines(scan) == ([2], [])


# Ways a module is taken whole, so that no name of it can be followed to a call.
_WHOLE_TAKES = {
    "returned": 'const load = () => require("../lib/api.js");\nload().default("/api/x");\n',
    "let": 'let m;\nm = require("../lib/api.js");\nm.default("/api/x");\n',
    "handed": 'const go = (m) => m.default("/api/x");\ngo(require("../lib/api.js"));\n',
    "pattern": 'const go = ({ default: send }) => send("/api/x");\ngo(require("../lib/api.js"));\n',
    "exported-on": 'exports.api = require("../lib/api.js");\nexports.api.default("/api/x");\n',
}


@pytest.mark.parametrize("take", _WHOLE_TAKES)
@pytest.mark.parametrize(
    "api",
    [
        DEFAULTS_IN_PLACE["literal-function"],
        "function send(url) { return fetch(url); }\nmodule.exports = { default: send };\n",
    ],
)
def test_a_literal_default_is_reported_where_its_module_is_taken_whole(
    scan_tree: Callable[..., Scan], api: str, take: str
) -> None:
    scan = _default_client_scan(scan_tree, api, _WHOLE_TAKES[take])
    rows, reported = _rows_and_reported_lines(scan)
    assert rows == []
    assert reported


def test_a_literal_default_of_the_files_own_function_is_quiet_where_it_shares_a_clients_name(
    scan_tree: Callable[..., Scan],
) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="request", url_arg=0, init_arg=1)
    tree = {
        "lib/api.js": "export async function request(url) { return fetch(url); }\n",
        "lib/fmt.js": "function request(o) { return { ...o }; }\nmodule.exports = { default: request };\n",
        "app/use.js": 'const steps = [require("../lib/fmt.js")];\nsteps.forEach((s) => s.default({}));\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [p for p in scan.problems if p.file == "frontend/app/use.js"] == []


@pytest.mark.parametrize(
    "api",
    [
        "exports = module.exports = {};\nexports.send = send;",
        'Object.defineProperty(exports, "__esModule", { value: true });\nexports.send = send;',
        'if (typeof module !== "undefined") module.exports.send = send;',
        "exports.__esModule = true;\nexports.send = send;",
        "module.exports = { a: 1 };\nmodule.exports.send = send;",
        "exports.send = void 0;\nexports.send = send;",
        "exports.other = exports.send = void 0;\nexports.send = send;\nexports.other = 1;",
    ],
)
def test_a_file_that_only_writes_its_exports_is_quiet(scan_tree: Callable[..., Scan], api: str) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="send", url_arg=0, init_arg=1)
    tree = {"lib/api.js": f"function send(url) {{ return fetch(url); }}\n{api}\n", "app/use.js": "\n"}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert scan.problems == []


# A client module's own export of the client: what takes it is followed, as for `export { send }`.
_OWN_EXPORTS = {
    "exports": "exports.send = send;",
    "module-exports": "module.exports.send = send;",
    "element": 'exports["send"] = send;',
}


@pytest.mark.parametrize("define", _OWN_EXPORTS)
@pytest.mark.parametrize(
    "export",
    ["send", "default"],
)
def test_a_client_modules_own_export_of_the_client_is_no_diagnostic(
    scan_tree: Callable[..., Scan], define: str, export: str
) -> None:
    written = _OWN_EXPORTS[define].replace('["send"]', f'["{export}"]').replace(".send", f".{export}")
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export=export, url_arg=0, init_arg=1)
    tree = {
        "lib/api.js": f"function send(url) {{ return fetch(url); }}\n{written}\n",
        "app/use.js": f'const m = require("../lib/api.js");\nm.{export}("/api/x");\n',
    }
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert [(c["file"], c["line"]) for c in scan.calls] == [("frontend/app/use.js", 2)]
    assert scan.problems == []


@pytest.mark.parametrize(
    "api",
    [
        "exports.send = send;\nexports.send = (u) => u;",
        "exports.send = send;\nmodule.exports = { other: 1 };",
        "const held = {};\nheld.send = send;",
        "exports.send = window.x ? send : null;",
        "window.api = exports.send = send;",
        "const g = exports.send = send;",
        "go(exports.send = send);",
        '(exports.send = send)("/api/x");',
        "exports.send = send;\nwindow.API = exports;",
        "exports.send = send;\nfor (const f of Object.values(exports)) f();",
        "var api = exports = module.exports = {};\nexports.send = send;\nwindow.API = api;",
        "window.API = module.exports = exports;\nexports.send = send;",
        "const api = module.exports = {};\nmodule.exports.send = send;",
        "reg(module.exports = exports);\nexports.send = send;",
        "exports.send = send;\nwindow.go = exports.send;",
        "exports.send = send;\nwindow.API = this;",
        "exports.send = send;\nexports.other = () => exports.send('/api/y');",
        "window.x && (exports.send = send);",
        'module.exports = require("./core.js");\nmodule.exports.send = send;',
        "const o = {};\nmodule.exports = o;\nmodule.exports.send = send;\nwindow.API = o;",
        "module.exports = window.API = {};\nmodule.exports.send = send;",
        "function app() {}\nexports = module.exports = app;\nexports.send = send;\nwindow.API = app;",
        'const api = Object.defineProperty(exports, "__esModule", { value: true });\nexports.send = send;\nwindow.API = api;',
    ],
)
def test_a_client_handed_on_where_it_is_not_the_export_is_reported(scan_tree: Callable[..., Scan], api: str) -> None:
    client = ClientSpec(kind="call", module="frontend/lib/api.js", export="send", url_arg=0, init_arg=1)
    tree = {"lib/api.js": f"function send(url) {{ return fetch(url); }}\n{api}\n", "app/use.js": "\n"}
    scan = scan_tree(tree, replace(JS_FRONTEND, clients=(FETCH_SPEC, client)))
    assert {p.file for p in scan.problems} == {"frontend/lib/api.js"}


_NESTED_METHOD_OPTIONS = {
    "in-a-request": ('{ url: "/a", request: { method: "POST" } }', "UNKNOWN"),
    "in-a-request-held": ('{ url: "/a", request: POSTED }', "UNKNOWN"),
    "in-another-option": ('{ url: "/a", http: { method: "DELETE" } }', "UNKNOWN"),
    "a-request-nobody-reads": ('{ url: "/a", request: given }', "UNKNOWN"),
    "a-request-without-one": ('{ url: "/a", request: { cache: "no-store" } }', "GET"),
    "no-request": ('{ url: "/a", request: undefined }', "GET"),
    "a-field-of-the-body": ('{ url: "/a", body: { method: "card" } }', "GET"),
    "a-name": ('{ url: "/a", filename: given }', "GET"),
    "a-spread-that-holds-one": ('{ url: "/a", ...{ request: POSTED } }', "UNKNOWN"),
    "a-spread-on-a-condition": ('{ url: "/a", ...(given && { request: { method: "POST" } }) }', "UNKNOWN"),
    "a-spread-without-one": ('{ url: "/a", ...{ request: { cache: "no-store" } } }', "GET"),
    "a-spread-inside-a-field": ('{ url: "/a", toast: { ...given, title: "x" } }', "GET"),
    "a-field-named-method": ('{ url: "/a", payment: { method: "card" } }', "GET"),
    "an-unread-method-elsewhere": ('{ url: "/a", http: { method: given } }', "UNKNOWN"),
}


@pytest.mark.parametrize("method_property", [None, "method"], ids=["no-method-property", "method-property"])
@pytest.mark.parametrize(("options", "method"), _NESTED_METHOD_OPTIONS.values(), ids=_NESTED_METHOD_OPTIONS)
def test_a_method_inside_another_option_is_not_the_default(
    scan_tree: Callable[..., Scan], options: str, method: str, method_property: str | None
) -> None:
    client = "export const download = (o: any) => fetch(o.url, o.request);\n"
    use = (
        'import { download } from "./api";\nconst POSTED = { method: "POST" };\n'
        f"export const run = (given: any) => download({options});\n"
    )
    spec = ClientSpec(
        kind="options",
        module="frontend/lib/api.ts",
        export="download",
        options_arg=0,
        url_property="url",
        method_property=method_property,
    )
    tree = {"tsconfig.json": TSCONFIG, "lib/api.ts": client, "lib/use.ts": use}
    assert [c["method"] for c in scan_tree(tree, replace(FRONTEND, clients=(spec,))).calls] == [method]
