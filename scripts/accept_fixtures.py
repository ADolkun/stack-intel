"""Made-up repositories of the four shapes the faults were seen in: a small FastAPI and Next.js app, a larger one (the
planted part of it), a monorepo of protocols and registries, and a repository of agent files.
"""

from __future__ import annotations

from textwrap import dedent


def text(body: str) -> str:
    return dedent(body).lstrip("\n")


def project(name: str) -> str:
    return text(f"""
        [project]
        name = "{name}"
        version = "0"
        requires-python = ">=3.14"
        dependencies = ["fastapi", "uvicorn"]
    """)


LOCK = text("""
    version = 1
    requires-python = ">=3.14"

    [[package]]
    name = "fastapi"
    version = "0.135.2"
    source = { registry = "https://pypi.org/simple" }
""")

TSCONFIG = (
    '{"compilerOptions": {"target": "es2022", "module": "esnext", "moduleResolution": "bundler",'
    ' "strict": true, "jsx": "preserve", "lib": ["es2022", "dom"], "paths": {"@/*": ["./*"]}}}\n'
)

# The small app: one wrapper, `apiFetch`, with its own `fetch`, and `apiJson` over it, which most calls use.
SMALL_API = text("""
    const BASE = process.env.NEXT_PUBLIC_API_URL ?? "";

    function apiPath(path: string) {
      return path.startsWith("/api") ? path : `/api${path}`;
    }

    export async function apiFetch(path: string, init?: RequestInit): Promise<Response> {
      const url = `${BASE}${apiPath(path)}`;
      const response = await fetch(url, init);
      return response;
    }

    export async function apiJson<T>(path: string, init?: RequestInit): Promise<T> {
      const response = await apiFetch(path, init);
      return response.json() as Promise<T>;
    }
""")

SMALL_CALLS = text("""
    import { apiFetch, apiJson } from "@/lib/api";

    export const streamChat = (body: string) => apiFetch("/api/v1/chat/stream", { method: "POST", body });
    export const changeAction = (caId: string) => apiJson(`/api/v1/change-actions/${encodeURIComponent(caId)}`);
    export const listReports = () => apiJson("/api/v1/reports");
    export const listTeams = () => apiJson("/api/v1/teams");
""")

SMALL_MAIN = text("""
    from fastapi import APIRouter, FastAPI

    app = FastAPI()
    api = APIRouter()


    @app.get("/healthz")
    def healthz():
        return {}


    @app.get("/readyz")
    def readyz():
        return {}


    @api.get("/me")
    def me():
        return {}


    @api.post("/chat/stream")
    def stream():
        return {}


    @api.get("/change-actions/{ca_id}")
    def change_action(ca_id: str):
        return {}


    @api.get("/reports")
    def reports():
        return []


    @api.get("/teams")
    def teams():
        return []


    app.include_router(api, prefix="/api/v1")
""")

SMALL_README = text("""
    # D

    ```text
    backend/    the API
    docs/       shared contract fixtures (read by both test suites)
    frontend/   the app
    ```

    The two test suites read [docs/contracts/](docs/contracts/).
""")

SMALL_CONFIG = text("""
    [backend]
    root = "backend"
    package = "d_backend"
    app = "d_backend.main:app"

    [frontend]
    root = "frontend"
    tsconfig = "frontend/tsconfig.json"

    [[frontend.clients]]
    kind = "call"
    module = "frontend/src/lib/api.ts"
    export = "apiFetch"
    base_path = ""

    [[frontend.clients]]
    kind = "call"
    module = "frontend/src/lib/api.ts"
    export = "apiJson"
    base_path = ""

    [[frontend.clients]]
    kind = "global"
    name = "fetch"
    same_origin_only = true

    [docs]
    scope = ["README.md"]
""")

SMALL_UNSET = {
    "README.md": SMALL_README,
    "Makefile": "dev:\n\tcd backend && uv run uvicorn d_backend.main:app --reload\n",
    "backend/pyproject.toml": project("d-backend"),
    "backend/uv.lock": LOCK,
    "backend/d_backend/__init__.py": "",
    "backend/d_backend/main.py": SMALL_MAIN,
    "frontend/package.json": '{"name": "d", "private": true, "dependencies": {"next": "15.0.0"}}\n',
    "frontend/tsconfig.json": TSCONFIG.replace('["./*"]', '["./src/*"]'),
    "frontend/src/lib/api.ts": SMALL_API,
    "frontend/src/lib/calls.ts": SMALL_CALLS,
    "frontend/src/app/page.tsx": "export default function Page() {\n  return <main />;\n}\n",
    "docs/contracts/a.json": '{"a": 1}\n',
    "docs/contracts/b.json": '{"b": 2}\n',
}


def small() -> dict[str, str]:
    return SMALL_UNSET | {".stack-intel/config.toml": SMALL_CONFIG}


# The large app's shapes: routes under several routers, one wrapper with unexported helpers over it, a download
# helper that takes its URL in an object, a plugin mounted behind a setting, and docs that name the routes.
APP_MAIN = text("""
    from fastapi import FastAPI

    from app_backend.api.routes import (
        analytics_vehicles,
        audit,
        health,
        holidays,
        locations,
        notes,
        onboarding,
        reports,
        v1_vehicles,
    )
    from app_backend.settings import settings
    from vendor_widgets import mount_widgets

    app = FastAPI()
    app.include_router(health.router)
    app.include_router(locations.router)
    app.include_router(notes.router)
    app.include_router(analytics_vehicles.router)
    app.include_router(onboarding.router)
    app.include_router(audit.router)
    app.include_router(holidays.router)
    app.include_router(reports.router)
    app.include_router(v1_vehicles.router, prefix="/api/v1")

    if settings.widgets_enabled:
        mount_widgets(app, settings.widgets_config_path)
""")


def routes_module(prefix: str, *routes: tuple[str, str, str], guard: str = "") -> str:
    head = ["from fastapi import APIRouter, Depends", ""]
    if guard:
        head.append(f"from app_backend.core.policy_dependencies import {guard}")
        head.append("")
    head.append(f'router = APIRouter(prefix="{prefix}")' if prefix else "router = APIRouter()")
    body = []
    depends = f", dependencies=[Depends({guard})]" if guard else ""
    for method, path, name in routes:
        body += ["", "", f'@router.{method}("{path}"{depends})', f"def {name}():", "    return {}"]
    return "\n".join(head + body) + "\n"


APP_API = text("""
    const BASE = process.env.NEXT_PUBLIC_API_URL ?? "";
    const VEHICLE_USAGE_PATH = "/analytics/vehicles";

    function apiPath(path: string) {
      return path.startsWith("/api") ? path : `/api${path}`;
    }

    export async function apiFetch(path: string, init?: RequestInit): Promise<Response> {
      const response = await fetch(`${BASE}${apiPath(path)}`, init);
      return response;
    }

    async function apiJson<T>(path: string, init?: RequestInit): Promise<T> {
      const response = await apiFetch(path, init);
      return response.json() as Promise<T>;
    }

    export const updateLocation = (locationId: string) => apiJson(`/locations/${locationId}`, { method: "PATCH" });
    export const patchVehicleNote = (vehicleId: string, noteId: string) =>
      apiJson(`/vehicles/${vehicleId}/notes/${noteId}`, { method: "PATCH" });
    export const loggerStatus = (vehicleId: string) => apiJson(`/vehicles/${vehicleId}/logger-status`);
    export const userStatus = (userId: string) => apiJson(`/onboarding/admin/users/${userId}/status`);
    export const vehicleUsageCsv = (query: string) => apiFetch(`${VEHICLE_USAGE_PATH}/export?${query}`);
""")

DOWNLOAD = text("""
    import { apiFetch } from "@/lib/api";

    export async function downloadExport(options: {
      url: string;
      filename: string;
      request?: RequestInit;
    }): Promise<Blob> {
      const response = await apiFetch(options.url, options.request);
      return response.blob();
    }
""")

EXPORTS = text("""
    import { downloadExport } from "@/lib/download";

    export const exportChanges = (query: string) =>
      downloadExport({ url: `/admin/audit/investigation/changes/export?${query}`, filename: "changes.csv" });

    export const exportHolidays = (body: string) =>
      downloadExport({
        url: "/holiday-certifications/export",
        filename: "holidays.pdf",
        request: { method: "POST", body },
      });
""")

API_REFERENCE = text("""
    # API reference

    ### `PATCH /locations/{location_id}`

    Updates a location.

    ### `GET /health`

    ### `GET /api/v1/vehicles`

    ### `POST /api/v1/vehicles/lookup`

    ### `GET /onboarding/status`

    ### `POST /device/v1/status`

    ### `GET /admin/reports/export`

    ### `PATCH /vehicles/{vehicle_id}/notes/{note_id}`

    ### `PUT /legacy-imports/{batch_id}`

    Retry with `POST /widgets/reload`.
""")

MODULES = text("""
    # Backend modules

    Guards come from `backend/app_backend/core/policy_dependencies.py`:

    ```python
    from app_backend.core.policy_dependencies import require_super_admin
    ```

    Run `scripts/sync_crm_users.py` for a full sync.

    ```mermaid
    flowchart LR
      SC["scripts/sync_crm_users.py<br/>(full re-sync)"]
    ```
""")

SKILL = text("""
    ---
    name: crm-integration
    description: Work on the CRM sync
    ---

    - `scripts/sync_crm_users.py` — Full re-sync of every enabled user (under `backend/`)
""")

ROUTE_SKILL = text("""
    ---
    name: code-intel-reference
    description: How to look routes up
    ---

    - `route_match` lists backend routes with their mount prefixes. Handler decorators on a `router` omit them.
""")

APP_CONFIG = text("""
    [backend]
    root = "backend"
    package = "app_backend"
    app = "app_backend.main:app"

    [frontend]
    root = "frontend"
    tsconfig = "frontend/tsconfig.json"

    [[frontend.clients]]
    kind = "call"
    module = "frontend/lib/api.ts"
    export = "apiFetch"
    base_path = ""

    [[frontend.clients]]
    kind = "call"
    module = "frontend/lib/api.ts"
    export = "apiJson"
    base_path = ""

    [[frontend.clients]]
    kind = "global"
    name = "fetch"
    same_origin_only = true

    [[frontend.clients]]
    kind = "options"
    module = "frontend/lib/download.ts"
    export = "downloadExport"
    url_property = "url"
    default_method = "GET"

    [docs]
    scope = ["README.md", "docs/**/*.md"]
""")


def app_plants() -> dict[str, str]:
    """What the reports' faults need, the same whether the rest of the app is small or large."""
    return {
        ".stack-intel/config.toml": APP_CONFIG,
        "README.md": "# A\n\nSee [the API](docs/api-reference.md).\n",
        "docs/api-reference.md": API_REFERENCE,
        "docs/backend-modules.md": MODULES,
        ".claude/skills/crm-integration/SKILL.md": SKILL,
        ".claude/skills/code-intel-reference/SKILL.md": ROUTE_SKILL,
        "backend/pyproject.toml": project("app-backend"),
        "backend/uv.lock": LOCK,
        "backend/app_backend/__init__.py": "",
        "backend/app_backend/main.py": APP_MAIN,
        "backend/app_backend/settings.py": text("""
            class Settings:
                widgets_enabled = False
                widgets_config_path = ""


            settings = Settings()
        """),
        "backend/app_backend/core/__init__.py": "",
        "backend/app_backend/core/policy_dependencies.py": text("""
            def require_super_admin():
                return True
        """),
        "backend/app_backend/api/__init__.py": "",
        "backend/app_backend/api/routes/__init__.py": "",
        "backend/app_backend/api/routes/health.py": routes_module("", ("get", "/health", "health")),
        "backend/app_backend/api/routes/locations.py": routes_module(
            "/locations",
            ("patch", "/{location_id}", "update_location"),
            ("delete", "/{location_id}", "delete_location"),
            guard="require_super_admin",
        ),
        "backend/app_backend/api/routes/notes.py": routes_module(
            "/vehicles/{vehicle_id}",
            ("patch", "/notes/{note_id}", "update_note"),
            ("delete", "/notes/{note_id}", "delete_note"),
            ("get", "/logger-status", "logger_status"),
        ),
        "backend/app_backend/api/routes/analytics_vehicles.py": routes_module(
            "/analytics/vehicles", ("get", "/summary", "summary"), ("get", "/export", "usage_export")
        ),
        "backend/app_backend/api/routes/onboarding.py": routes_module(
            "",
            ("get", "/onboarding/status", "onboarding_status"),
            ("get", "/onboarding/admin/users/{user_id}/status", "user_status"),
            ("post", "/device/v1/status", "device_status"),
        ),
        "backend/app_backend/api/routes/audit.py": routes_module(
            "/admin/audit/investigation", ("get", "/changes/export", "export_changes_csv")
        ),
        "backend/app_backend/api/routes/holidays.py": routes_module(
            "/holiday-certifications", ("post", "/export", "export_certifications")
        ),
        "backend/app_backend/api/routes/reports.py": routes_module("", ("get", "/admin/reports/export", "report_csv")),
        "backend/app_backend/api/routes/v1_vehicles.py": routes_module(
            "/vehicles", ("get", "", "list_vehicles"), ("post", "/lookup", "lookup")
        ),
        "backend/scripts/sync_crm_users.py": "def main():\n    return 0\n",
        "frontend/package.json": '{"name": "a", "private": true, "dependencies": {"next": "15.0.0"}}\n',
        "frontend/tsconfig.json": TSCONFIG,
        "frontend/lib/api.ts": APP_API,
        "frontend/lib/download.ts": DOWNLOAD,
        "frontend/lib/exports.ts": EXPORTS,
    }


# The monorepo of protocols and registries, with a demo app in its cookbook.
CONNECTOR = text("""
    from typing import Protocol


    class Connector(Protocol):
        @property
        def name(self) -> str: ...

        def healthcheck(self) -> bool: ...

        def fetch_rows(self) -> list[str]: ...
""")

IMPLEMENTERS = "".join(
    text(f"""
        class {kind}Connector:
            name = "{kind.lower()}"

            def healthcheck(self) -> bool:
                return True

            def fetch_rows(self) -> list[str]:
                return []


    """)
    for kind in ("Sql", "Rest", "File")
)

AUDITS = text("""
    from typing import Protocol

    from audit.completeness import CompletenessCheck


    class AuditCheck(Protocol):
        @property
        def audit_id(self) -> str: ...

        def run(self) -> bool: ...


    class BlankZeroCheck:
        audit_id = "blank_zero"

        def run(self) -> bool:
            return True


    CHECKS = [BlankZeroCheck, CompletenessCheck]
""")

COMPLETENESS = text("""
    AUDIT_ID = "fastener_completeness"


    class CompletenessCheck:
        @property
        def audit_id(self) -> str:
            return AUDIT_ID

        def run(self) -> bool:
            return True
""")

DEMO_APP = text("""
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse

    app = FastAPI()


    @app.get("/status")
    def status():
        return {}


    @app.get("/fastener-audit/runs")
    def runs():
        return []


    @app.post("/reservations/{reservation_id}/checkout")
    def checkout(reservation_id: str):
        return {}


    @app.get("/locations")
    def locations():
        return []


    @app.post("/locations")
    def create_location():
        return {}


    @app.get("/ask")
    def ask():
        return HTMLResponse("<script>fetch('/chat')</script>")
""")

SECOND_APP = text("""
    import uvicorn
    from fastapi import FastAPI


    def create_demo_app() -> FastAPI:
        demo = FastAPI()

        @demo.post("/chat")
        def chat():
            return {}

        return demo


    def main() -> None:
        uvicorn.run(create_demo_app())

""")

NOISE_DOC = text("""
    # Notes from reviews

    The `POST /chat` demo serves the page.

    Fit is checked for WS / SS teams.

    | Parts                                 |
    | ------------------------------------- |
    | P-100 / P-200 / BOLT&WS / 0.04 / kg   |

    A planned approval route, `POST /fastener-audit/runs/{run_id}/approve`, is next (no such route exists today).

    `PATCH /reservations/{reservation_id}/checkout` was proposed but never implemented.

    `POST`/`PATCH /locations` now require `short_name`.
""")

UPSTREAM_DOC = text("""
    # Upstream export

    The upstream system sends `CombinationNotReqd` and `DeletedCodes` for a part it retired.
""")


def mono() -> dict[str, str]:
    return {
        ".stack-intel/config.toml": text("""
            [backend]
            root = "cookbook/demo/api/src"
            package = "api"
            app = "api.main:app"

            [docs]
            scope = ["README.md", "docs/**/*.md", "packages/**/*.md"]

            [[registries]]
            name = "audit"
            protocol = "AuditCheck"
            key = "audit_id"

            [[registries]]
            name = "connector"
            protocol = "Connector"
            key = "name"
        """),
        "README.md": text("""
            # B

            Run the demo with `uv run uvicorn api.main:app --app-dir cookbook/demo/api/src`.
        """),
        "pyproject.toml": project("b"),
        "uv.lock": LOCK,
        "packages/core/src/connector/__init__.py": "",
        "packages/core/src/connector/base.py": CONNECTOR,
        "packages/core/src/connector/builtin.py": IMPLEMENTERS,
        "packages/audit/src/audit/__init__.py": "",
        "packages/audit/src/audit/checks.py": AUDITS,
        "packages/audit/src/audit/completeness.py": COMPLETENESS,
        "packages/audit/tests/test_completeness.py": text("""
            from audit import completeness


            def test_id():
                assert completeness.AUDIT_ID
        """),
        "cookbook/demo/api/pyproject.toml": project("demo-api")
        + '\n[project.scripts]\nchat-demo = "api.knowledge_chat_demo:main"\n',
        "cookbook/demo/api/src/api/__init__.py": "",
        "cookbook/demo/api/src/api/main.py": DEMO_APP,
        "cookbook/demo/api/src/api/knowledge_chat_demo.py": SECOND_APP,
        "packages/core/README.md": text("""
            # Core

            A connector (`packages/core/src/connector/base.py`) implements `name`, `healthcheck()` and `fetch_rows()`.
        """),
        "docs/guides/core-sdk.md": text("""
            # SDK

            Every `Connector` has `name`, `healthcheck()` and `fetch_rows()`.
        """),
        "docs/rules.md": text("""
            # Rules

            Do not add `Connector` members to another class.

            | Field  | Meaning              |
            | ------ | -------------------- |
            | `name` | the skill's own name |
        """),
        "docs/reviews.md": NOISE_DOC,
        "docs/upstream.md": UPSTREAM_DOC,
    }


def mono_converted() -> dict[str, str]:
    """A converted archive with Word's bookmarks, in a repository that has no [docs.rules] for it."""
    return {
        "docs/extracted-text/spec.md": text("""
            # Spec

            See [the scope](#_Toc104357913) and [the limits](#_Toc104357914).

            ## Scope

            ## Limits
        """)
    }


# The repository of agent files: everything under dot directories.
HOOK = text("""
    def module_cmd(module: str) -> list[str]:
        return ["python3", "-m", module]
""")

CALLER = text("""
    from workbrief_hook import module_cmd


    def main():
        return module_cmd("notes")
""")

REVIEWER = text("""
    ---
    name: reviewer
    description: Reviews a change
    ---

    When you need your own checkout, for example to run a test: `S=$(~/.claude/skills/pr-fix/scratch_worktree.sh add <checkout>)`.
""")


def agent_files() -> dict[str, str]:
    return {
        ".stack-intel/config.toml": text("""
            [docs]
            scope = ["**/*.md"]

            [docs.home_paths]
            "~/.claude/skills" = ".agents/skills"
            "~/.claude" = ".claude"
            "~/.agents" = ".agents"
        """),
        ".claude/CLAUDE.md": "# Rules\n\nThe hooks are in `.claude/hooks/`.\n",
        ".claude/hooks/workbrief_hook.py": HOOK,
        ".claude/hooks/precompact_notes.py": CALLER,
        ".claude/agents/reviewer.md": REVIEWER,
        ".agents/skills/pr-fix/scratch_worktree.sh": "#!/bin/sh\necho ok\n",
        ".agents/skills/pr-fix/SKILL.md": "---\nname: pr-fix\ndescription: Fix a pull request\n---\n\nFix it.\n",
        ".agents/skills/ticket/SKILL.md": text("""
            ---
            name: ticket
            description: Work on a ticket
            ---

            Start in a clean checkout from `~/.claude/skills/pr-fix/scratch_worktree.sh`.
        """),
        ".claude/pr-watch/README.md": "# Watch\n\nCreate `~/.claude/pr-watch/PAUSE` to pause the watcher.\n",
        ".claude/pr-watch/launchd.md": text("""
            # launchd

            The plist sets `StartInterval` and `AbandonProcessGroup`.
        """),
        ".claude/memory/other-project.md": text("""
            ---
            name: other-project
            description: Notes on another repository
            metadata:
              type: project
            ---

            In the other repository `reconcile_ledger()` is tested by `tests/test_ledger.py`.
        """),
        ".local/bin/netup.py": "def main():\n    return 0\n",
    }
