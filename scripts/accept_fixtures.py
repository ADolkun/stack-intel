"""The invented repositories the cases run on, all about keeping bees: a small FastAPI and Next.js app, a larger one
(only the part the cases plant), a monorepo of protocols and registries, and a repository of agent files.
"""

from __future__ import annotations

from textwrap import dedent


def text(body: str) -> str:
    return dedent(body).lstrip("\n")


def project(name: str) -> str:
    return text(f"""
        [project]
        name = "{name}"
        version = "0.4.0"
        requires-python = ">=3.14"
        dependencies = ["uvicorn", "fastapi"]
    """)


LOCK = text("""
    version = 1
    requires-python = ">=3.14"

    [[package]]
    name = "fastapi"
    version = "0.136.1"
    source = { registry = "https://pypi.org/simple" }
""")

TSCONFIG = (
    '{"compilerOptions": {"strict": true, "jsx": "preserve", "target": "es2023", "lib": ["dom", "es2023"],'
    ' "module": "esnext", "moduleResolution": "bundler", "paths": {"~/*": ["./*"]}}}\n'
)

SMALL_CLIENT = text("""
    const ORIGIN = process.env.NEXT_PUBLIC_HIVE_ORIGIN ?? "";

    export function sendHive(route: string, options?: RequestInit): Promise<Response> {
      const address = `${ORIGIN}${route.startsWith("/rest/") ? route : `/rest${route}`}`;
      const pending = fetch(address, options);
      return pending;
    }

    export async function readHive<T>(route: string, options?: RequestInit): Promise<T> {
      const reply = await sendHive(route, options);
      return (await reply.json()) as T;
    }
""")

SMALL_REQUESTS = text("""
    import { readHive, sendHive } from "~/net/client";

    export function logRefill(grams: number) {
      return sendHive("/rest/v2/smoker/refill/log", { method: "POST", body: String(grams) });
    }
    export function frameWeight(frame: number) {
      return readHive(`/rest/v2/frames/${frame}/weight`);
    }
    export const shelfJars = () => readHive("/rest/v2/jars");
    export const queenLines = () => readHive("/rest/v2/queens/lineage");
""")

SMALL_MAIN = text("""
    from fastapi import APIRouter, FastAPI

    app = FastAPI()
    router = APIRouter()


    @app.get("/ping")
    def ping():
        return "pong"


    @router.get("/keeper/badge")
    def keeper_badge():
        return {"colour": "amber"}


    @router.post("/smoker/refill/log")
    def log_refill():
        return None


    @router.get("/frames/{frame_no}/weight")
    def frame_weight(frame_no: int):
        return 1.9


    @router.get("/jars")
    def shelf_jars():
        return []


    @router.get("/queens/lineage")
    def queen_lines():
        return []


    app.include_router(router, prefix="/rest/v2")
""")

SMALL_README = text("""
    # Apiary notebook

    Where things are:

    ```text
    server/     FastAPI service
    samples/    logged hive weights that the tests of both halves load
    web/        screens for the keepers
    ```

    Bring a new scale's export into [the readings folder](samples/scale-readings/) before the first run.
    The colour on a keeper's card comes from `keeper_badge`.
""")

SMALL_CONFIG = text("""
    [backend]
    root = "server"
    package = "apiary"
    app = "apiary.main:app"

    [frontend]
    root = "web"
    tsconfig = "web/tsconfig.json"

    [[frontend.clients]]
    kind = "call"
    module = "web/src/net/client.ts"
    export = "sendHive"
    base_path = ""

    [[frontend.clients]]
    kind = "call"
    module = "web/src/net/client.ts"
    export = "readHive"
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
    "Makefile": "serve:\n\tcd server && uv run uvicorn apiary.main:app --port 8812 --reload\n",
    "server/pyproject.toml": project("apiary"),
    "server/uv.lock": LOCK,
    "server/apiary/__init__.py": "",
    "server/apiary/main.py": SMALL_MAIN,
    "web/package.json": '{"name": "apiary-web", "private": true, "dependencies": {"next": "15.3.1"}}\n',
    "web/tsconfig.json": TSCONFIG.replace('["./*"]', '["./src/*"]'),
    "web/src/net/client.ts": SMALL_CLIENT,
    "web/src/net/requests.ts": SMALL_REQUESTS,
    "web/src/app/page.tsx": "export default function KeeperHome() {\n  return <section />;\n}\n",
    "samples/scale-readings/april.csv": "hive,kg\n7,31.4\n",
    "samples/scale-readings/june.csv": "hive,kg\n7,48.0\n12,44.6\n",
}


def small() -> dict[str, str]:
    return SMALL_UNSET | {".stack-intel/config.toml": SMALL_CONFIG}


# The large app: several routers, a wrapper with a helper it does not export, a download helper given its URL inside an
# object, routes added by an installed package behind a setting, and docs that name the routes.
APP_MAIN = text("""
    from candlery import open_candle_shop
    from fastapi import FastAPI

    from honeyhouse.options import options
    from honeyhouse.web import certificates, enrolment, inspections, public_jars, pulse, residue, treasury, yards, yields

    app = FastAPI(title="Honey house")
    app.include_router(pulse.router)
    app.include_router(yards.router)
    app.include_router(inspections.router)
    app.include_router(yields.router)
    app.include_router(enrolment.router)
    app.include_router(residue.router)
    app.include_router(certificates.router)
    app.include_router(treasury.router)
    app.include_router(public_jars.router, prefix="/open/v2")

    if options.candle_shop:
        open_candle_shop(app, options.catalogue_file)
""")


def routes_module(prefix: str, *routes: tuple[str, str, str], guard: str = "") -> str:
    head = ["from fastapi import APIRouter, Depends", ""]
    if guard:
        head.append(f"from honeyhouse.access.gatekeeping import {guard}")
        head.append("")
    head.append(f'router = APIRouter(prefix="{prefix}")' if prefix else "router = APIRouter()")
    body = []
    depends = f", dependencies=[Depends({guard})]" if guard else ""
    for method, path, name in routes:
        body += ["", "", f'@router.{method}("{path}"{depends})', f"def {name}():", "    return None"]
    return "\n".join(head + body) + "\n"


APP_CLIENT = text("""
    const ORIGIN = process.env.NEXT_PUBLIC_HIVE_ORIGIN ?? "";
    const NECTAR_FLOW = "/harvest/nectar/flow";

    const mounted = (route: string) => (route.startsWith("/rest/") ? route : `/rest${route}`);

    export async function sendHive(route: string, options?: RequestInit): Promise<Response> {
      return await fetch(`${ORIGIN}${mounted(route)}`, options);
    }

    async function readHive<T>(route: string, options?: RequestInit): Promise<T> {
      const reply = await sendHive(route, options);
      return (await reply.json()) as T;
    }

    export const redrawFence = (yard: string) => readHive(`/yards/${yard}/boundary`, { method: "PATCH" });

    export function amendVisit(hive: string, visit: number) {
      return readHive(`/hives/${hive}/inspections/${visit}`, { method: "PATCH" });
    }

    export const batteryLevel = (hive: string) => readHive(`/hives/${hive}/scale/battery`);
    export const menteeProgress = (keeper: string) => readHive(`/enrol/mentor/keepers/${keeper}/progress`);
    export const flowSheet = (range: string) => sendHive(`${NECTAR_FLOW}/spreadsheet?${range}`);
""")

SHEETS = text("""
    import { sendHive } from "~/net/client";

    type Sheet = { endpoint: string; saveAs: string; send?: RequestInit };

    export async function saveSheet(sheet: Sheet): Promise<File> {
      const reply = await sendHive(sheet.endpoint, sheet.send);
      return new File([await reply.blob()], sheet.saveAs);
    }
""")

PAPERWORK = text("""
    import { saveSheet } from "~/net/sheets";

    export function residueSheet(season: string) {
      return saveSheet({ endpoint: `/lab/residue/samples/download?${season}`, saveAs: "residue.tsv" });
    }

    export function sealSheet(lot: string) {
      return saveSheet({
        saveAs: "seals.pdf",
        send: { method: "POST", body: lot },
        endpoint: "/organic-seals/batch/print",
      });
    }
""")

ENDPOINTS = text("""
    # What the screens and gateways ask for

    #### Redraw a fence with `PATCH /yards/{yard_code}/boundary`

    The body lists the new corners.

    ## Uptime

    A monitor knocks on `GET /pulse` every minute.

    ## Jars

    - This season's batches come from `GET /open/v2/jars`.
    - A lid code goes to `POST /open/v2/jars/trace` to find its yard.

    ## New members

    Their progress is at `GET /enrol/progress`.
    Scale gateways report to `POST /scales/gateway/v4/progress`.

    ## Sheets

    | Sheet         | Call                              |
    | ------------- | --------------------------------- |
    | Takings       | `GET /treasury/spreadsheet`       |
    | Flow digest   | `GET /harvest/nectar/flow/digest` |

    ## Visits

    Correct a visit with `PATCH /hives/{hive_id}/inspections/{visit_no}`.

    ## Candles

    Gift wrap is set by `PUT /candle-shop/orders/{order_ref}/wrap`.
    New prices show after `POST /candle-shop/reindex`.
""")

LAYOUT = text("""
    # How the service is laid out

    Only a head keeper may move a fence; `service/honeyhouse/access/gatekeeping.py` decides who that is.
    A handler asks it so:

    ```python
    from honeyhouse.access.gatekeeping import require_head_keeper
    ```

    Weights a gateway dropped are fetched again by `tools/pull_scales.py`.

    ```mermaid
    graph TD
      timer --> PS["tools/pull_scales.py<br/>nightly"]
    ```
""")

SCALE_SKILL = text("""
    ---
    name: scale-backfill
    description: Refill the hive weight table
    ---

    After a gateway outage, go to `service/` and run `tools/pull_scales.py` to fill the holes.
""")

HANDLER_SKILL = text("""
    ---
    name: find-handlers
    description: Trace a URL to the code that answers it
    ---

    A decorator shows only the tail of a URL: whatever hangs on a `router` gets that router's prefix in front.
""")

APP_CONFIG = text("""
    [backend]
    root = "service"
    package = "honeyhouse"
    app = "honeyhouse.main:app"

    [frontend]
    root = "web"
    tsconfig = "web/tsconfig.json"

    [[frontend.clients]]
    kind = "call"
    module = "web/net/client.ts"
    export = "sendHive"
    base_path = ""

    [[frontend.clients]]
    kind = "call"
    module = "web/net/client.ts"
    export = "readHive"
    base_path = ""

    [[frontend.clients]]
    kind = "global"
    name = "fetch"
    same_origin_only = true

    [[frontend.clients]]
    kind = "options"
    module = "web/net/sheets.ts"
    export = "saveSheet"
    url_property = "endpoint"
    default_method = "GET"

    [docs]
    scope = ["README.md", "docs/**/*.md"]
""")


def app_plants() -> dict[str, str]:
    """What the faults need of the large app."""
    return {
        ".stack-intel/config.toml": APP_CONFIG,
        "README.md": "# Honey house\n\nStart with [the endpoint list](docs/hive-endpoints.md).\n",
        "docs/hive-endpoints.md": ENDPOINTS,
        "docs/service-layout.md": LAYOUT,
        ".claude/skills/scale-backfill/SKILL.md": SCALE_SKILL,
        ".claude/skills/find-handlers/SKILL.md": HANDLER_SKILL,
        "service/pyproject.toml": project("honeyhouse"),
        "service/uv.lock": LOCK,
        "service/honeyhouse/__init__.py": "",
        "service/honeyhouse/main.py": APP_MAIN,
        "service/honeyhouse/options.py": text("""
            class Options:
                candle_shop = False
                catalogue_file = ""


            options = Options()
        """),
        "service/honeyhouse/access/__init__.py": "",
        "service/honeyhouse/access/gatekeeping.py": text("""
            def require_head_keeper():
                return "head"
        """),
        "service/honeyhouse/web/__init__.py": "",
        "service/honeyhouse/web/pulse.py": routes_module("", ("get", "/pulse", "pulse")),
        "service/honeyhouse/web/yards.py": routes_module(
            "/yards",
            ("patch", "/{yard_code}/boundary", "redraw_boundary"),
            ("delete", "/{yard_code}/boundary", "drop_boundary"),
            guard="require_head_keeper",
        ),
        "service/honeyhouse/web/inspections.py": routes_module(
            "/hives/{hive_id}",
            ("patch", "/inspections/{visit_no}", "amend_inspection"),
            ("delete", "/inspections/{visit_no}", "strike_inspection"),
            ("get", "/scale/battery", "scale_battery"),
        ),
        "service/honeyhouse/web/yields.py": routes_module(
            "/harvest/nectar/flow", ("get", "/digest", "flow_digest"), ("get", "/spreadsheet", "flow_spreadsheet")
        ),
        "service/honeyhouse/web/enrolment.py": routes_module(
            "",
            ("get", "/enrol/progress", "own_progress"),
            ("get", "/enrol/mentor/keepers/{keeper_id}/progress", "mentee_progress"),
            ("post", "/scales/gateway/v4/progress", "gateway_progress"),
        ),
        "service/honeyhouse/web/residue.py": routes_module(
            "/lab/residue", ("get", "/samples/download", "download_samples")
        ),
        "service/honeyhouse/web/certificates.py": routes_module(
            "/organic-seals", ("post", "/batch/print", "print_seals")
        ),
        "service/honeyhouse/web/treasury.py": routes_module("", ("get", "/treasury/spreadsheet", "takings_sheet")),
        "service/honeyhouse/web/public_jars.py": routes_module(
            "/jars", ("get", "", "list_batches"), ("post", "/trace", "trace_lid")
        ),
        "service/tools/pull_scales.py": "def pull():\n    return []\n",
        "web/package.json": '{"name": "honeyhouse-web", "private": true, "dependencies": {"next": "15.3.1"}}\n',
        "web/tsconfig.json": TSCONFIG,
        "web/net/client.ts": APP_CLIENT,
        "web/net/sheets.ts": SHEETS,
        "web/net/paperwork.ts": PAPERWORK,
    }


EXTRACTOR = text("""
    from typing import Protocol


    class Extractor(Protocol):
        @property
        def label(self) -> str: ...

        def spin_ready(self) -> bool: ...

        def drain(self) -> float: ...
""")

MACHINES = "\n\n".join(
    text(f"""
        class {kind}Extractor:
            label = "{kind.lower()}"

            def spin_ready(self) -> bool:
                return True

            def drain(self) -> float:
                return 0.0
    """)
    for kind in ("Radial", "Tangential", "Press")
)

HIVE_TESTS = text("""
    from typing import Protocol

    from inspection.brood import BroodPatternTest


    class HiveTest(Protocol):
        @property
        def test_code(self) -> str: ...

        def judge(self) -> bool: ...


    class MiteDropTest:
        test_code = "mite_drop"

        def judge(self) -> bool:
            return False


    class StoresTest:
        def __init__(self, box: str = "shallow") -> None:
            self.box = box

        @property
        def test_code(self) -> str:
            return f"stores-{self.box}"

        def judge(self) -> bool:
            return True


    ON_THE_ROUND = [MiteDropTest, BroodPatternTest, StoresTest]
""")

BROOD = text("""
    BROOD_CODE = "brood_pattern"
    CELLS_SAMPLED = 100


    class BroodPatternTest:
        @property
        def test_code(self) -> str:
            return BROOD_CODE

        def judge(self) -> bool:
            return True
""")

# The module is handed on in each way a test does it, which reading one of its constants is not.
BROOD_TEST = text("""
    import importlib

    from inspection import brood


    def reread(module):
        return importlib.reload(module)


    def test_code_survives_a_reload(monkeypatch):
        monkeypatch.setattr(brood, "CELLS_SAMPLED", 3)
        assert reread(brood).BROOD_CODE
""")

KIOSK_APP = text("""
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse

    app = FastAPI()


    @app.get("/kiosk/heartbeat")
    def heartbeat():
        return "up"


    @app.get("/mite-surveys")
    def surveys():
        return []


    @app.post("/loans/{loan_no}/hand-back")
    def hand_back(loan_no: int):
        return None


    @app.get("/stock/jars")
    def jar_stock():
        return []


    @app.post("/stock/jars")
    def add_jars():
        return None


    @app.get("/help")
    def help_page():
        return HTMLResponse("<form onsubmit=\\"fetch('/queries')\\"></form>")
""")

HELPDESK = text("""
    import uvicorn
    from fastapi import FastAPI


    def build_helpdesk() -> FastAPI:
        desk = FastAPI(title="help desk")

        @desk.post("/queries")
        def take_query():
            return None

        return desk


    def main() -> None:
        uvicorn.run(build_helpdesk(), port=8813)
""")

MEETING_NOTES = text("""
    # Committee notes

    Visitors type a question and the help desk takes it in over `POST /queries`.

    Stands marked WS / NE get shade cloth in the afternoon.

    | Lid   | Stamp                               |
    | ----- | ----------------------------------- |
    | screw | L-82 / L-83 / CAP&WS / 3.5 / crate  |

    Countersigning a count would go through `POST /mite-surveys/{survey_no}/countersign`; there is no such endpoint yet.

    We floated `PATCH /loans/{loan_no}/hand-back` for part returns, and nobody ever built it.

    Both `POST`/`PATCH /stock/jars` turn away a jar without a batch label.
""")

SCALE_VENDOR = text("""
    # The weighbridge feed

    A dead load cell arrives as `TareNotEstablished`, and hives lifted off their stand under `RetiredPlatforms`.
""")


def mono() -> dict[str, str]:
    return {
        ".stack-intel/config.toml": text("""
            [backend]
            root = "examples/kiosk/service/src"
            package = "kiosk"
            app = "kiosk.main:app"

            [docs]
            scope = ["README.md", "docs/**/*.md", "packages/**/*.md"]

            [[registries]]
            name = "hive-test"
            protocol = "HiveTest"
            key = "test_code"

            [[registries]]
            name = "extractor"
            protocol = "Extractor"
            key = "label"
        """),
        "README.md": text("""
            # Honey co-op

            The kiosk starts with `uv run uvicorn kiosk.main:app --app-dir examples/kiosk/service/src`.
        """),
        "pyproject.toml": project("honey-coop"),
        "uv.lock": LOCK,
        "packages/extraction/src/extraction/__init__.py": "",
        "packages/extraction/src/extraction/base.py": EXTRACTOR,
        "packages/extraction/src/extraction/machines.py": MACHINES,
        "packages/inspection/src/inspection/__init__.py": "",
        "packages/inspection/src/inspection/hive_tests.py": HIVE_TESTS,
        "packages/inspection/src/inspection/brood.py": BROOD,
        "packages/inspection/tests/test_brood.py": BROOD_TEST,
        "examples/kiosk/service/pyproject.toml": project("kiosk")
        + '\n[project.scripts]\nhelpdesk = "kiosk.helpdesk:main"\n',
        "examples/kiosk/service/src/kiosk/__init__.py": "",
        "examples/kiosk/service/src/kiosk/main.py": KIOSK_APP,
        "examples/kiosk/service/src/kiosk/helpdesk.py": HELPDESK,
        "packages/extraction/README.md": text("""
            # Extraction

            Each machine built on `packages/extraction/src/extraction/base.py` has a `label`, a `spin_ready()` check
            and a `drain()` step.
        """),
        "docs/guides/extractor-kit.md": text("""
            # Adding a machine

            An `Extractor` needs three things: `label`, `spin_ready()` and `drain()`.
        """),
        "docs/guides/cleaning.md": "# Cleaning\n\nTick off [the rinse list](rinse-list.md) after a spin.\n",
        "docs/guides/rinse-list.md": "# Rinse list\n\nDrum, sieve, tap.\n",
        "docs/house-rules.md": text("""
            # House rules

            A class that is no `Extractor` keeps off its method names.

            | Column  | What goes in it                |
            | ------- | ------------------------------ |
            | `label` | the sticker on the honey drum  |
        """),
        "docs/meeting-notes.md": MEETING_NOTES,
        "docs/scale-vendor.md": SCALE_VENDOR,
    }


def mono_converted() -> dict[str, str]:
    """A document converted from Word, its bookmark links kept, in a folder no [docs.rules] entry covers."""
    return {
        "docs/from-word/hive-manual.md": text("""
            # Hive manual

            See [frame spacing](#_Toc55820341) and, before winter, [syrup](#_Toc55820367).

            ## Frame spacing

            ## Syrup
        """)
    }


HOOK = text("""
    def puff_command(hive: str) -> list[str]:
        return ["printf", "%s", hive]
""")

CALLER = text("""
    from smoke_timer import puff_command


    def main():
        return puff_command("north")
""")

INSPECTOR = text("""
    ---
    name: inspector
    description: Checks hive records
    ---

    Never edit the live logbook. To try an import, for example, take a copy first:
    `COPY=$(~/.claude/skills/frame-count/copy_logbook.sh make <logbook>)`.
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
        ".claude/CLAUDE.md": "# Workshop\n\nTimers and reminders are hooks, kept in `.claude/hooks/`.\n",
        ".claude/hooks/smoke_timer.py": HOOK,
        ".claude/hooks/session_wrap.py": CALLER,
        ".claude/agents/inspector.md": INSPECTOR,
        ".agents/skills/frame-count/copy_logbook.sh": '#!/bin/sh\ncp "$2" "$2.copy"\n',
        ".agents/skills/frame-count/SKILL.md": (
            "---\nname: frame-count\ndescription: Count the frames in each box\n---\n\nCount box by box.\n"
        ),
        ".agents/skills/harvest-day/SKILL.md": text("""
            ---
            name: harvest-day
            description: Get ready to extract
            ---

            Harvest figures go into a logbook of your own, made by `~/.claude/skills/frame-count/copy_logbook.sh`.
        """),
        ".claude/swarm-alerts/README.md": (
            "# Swarm alerts\n\nTo mute the alerts, touch `~/.claude/swarm-alerts/SNOOZE`.\n"
        ),
        ".claude/swarm-alerts/job-file.md": text("""
            # The job file

            `ThrottleInterval` spaces the restarts, and `SessionCreate` stays off.
        """),
        ".claude/memory/orchard-bot.md": text("""
            ---
            name: orchard-bot
            description: What I learned in the orchard bot's repository
            metadata:
              type: project
            ---

            Over there `prune_schedule()` is covered by `spec/test_pruning.py`.
        """),
        ".local/bin/chime.py": "def ring():\n    return 3\n",
    }
