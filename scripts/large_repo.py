"""Write a large, made-up application repository, to measure what stack-intel costs on one.

    uv run --locked python scripts/large_repo.py DEST [--scale {1,2,4}]

DEST, a new or empty directory, becomes a git repository with one commit: an API served by FastAPI, pages for Next.js that
call it through one `fetch` wrapper, Markdown docs, agent instruction files and `.stack-intel/config.toml`. Every run
writes the same files and the same commit. Size and shape are those of a real application on which stack-intel is slow:
many modules that import each other, `include_router` prefixes held by names, and docs full of references. A larger
scale holds as many more areas of the same shape, each with domains, routers and docs of its own.

On the clean tree `route-check` passes without reading the code, so time it after a change. To make it fail, at any
scale, change the `@router.patch` of `backend/app/domains/orders/router.py` to `@router.put`: the frontend calls every
PATCH route.
"""

from __future__ import annotations

import argparse
import os
import random
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from textwrap import indent

SEED = 20260115
COMMIT_DATE = "2026-01-15T10:00:00+00:00"

# One area per unit of scale. The first one's domains and docs carry no area name.
AREAS = ("", "partner", "internal", "regional")
SCALES = (1, 2, 4)
# Plural and singular: one business domain each, with a public and an admin router.
DOMAINS = [
    pair.split(":")
    for pair in """orders:order invoices:invoice shipments:shipment catalogs:catalog inventories:inventory
    payments:payment refunds:refund customers:customer vendors:vendor contracts:contract projects:project
    tickets:ticket messages:message reports:report exports:export schedules:schedule bookings:booking venues:venue
    events:event surveys:survey campaigns:campaign coupons:coupon rewards:reward wallets:wallet ledgers:ledger
    budgets:budget expenses:expense timesheets:timesheet assets:asset devices:device licenses:license
    subscriptions:subscription plans:plan quotes:quote leads:lead deals:deal accounts:account teams:team roles:role
    grants:grant audits:audit alerts:alert webhooks:webhook connectors:connector documents:document folders:folder
    comments:comment reviews:review ratings:rating recipes:recipe menus:menu warehouses:warehouse drivers:driver
    lanterns:lantern parcels:parcel returns:return_request claims:claim policies:policy lessons:lesson
    courses:course exams:exam""".split()
]

# Every entity has these, so their names are defined many times; any other name is defined once or a few times.
COMMON_FIELDS = ["status", "created_at", "updated_at"]
FIELDS = """owner_id total_cents currency priority due_date source_channel region_code
quantity reference_code notes archived_at is_active tags revision external_id checked_by starts_at ends_at
unit_price discount_rate tax_rate settled_at retry_count expires_at display_name rank_position parent_id""".split()
VERBS = """load build apply collect normalize validate serialize merge summarize filter rank sync archive restore
estimate reconcile publish render resolve assign expire notify group index score compact rotate replay""".split()
SUBJECTS = """batch summary window snapshot totals changes defaults metadata history queue report limits schedule
labels balance payload preview digest outline counters""".split()
SETTINGS = """page_size max_batch_size cache_seconds retry_limit export_limit default_currency request_timeout
audit_enabled notify_owner archive_after_days""".split()
CORE_MODULES = """db logging errors security clock pagination money text storage mailer locks tracing metrics
serialization retries health limits""".split()
# Modules of a domain that import from the project, and those that import only the standard library and pydantic.
LINKED = """events validators mappers filters tasks permissions queries policies notifications serializers
workflows""".split()
PLAIN = ["exceptions", "formatters", "metrics", "cache"]
COMPONENTS = ["List", "Table", "Form", "Detail", "Card", "Filters", "Toolbar", "Stats", "Timeline", "Dialog"]
FRONT_MODULES = ["utils", "constants", "store", "validation", "formatters"]


def camel(name: str) -> str:
    return "".join(part.title() for part in name.split("_"))


def lower_camel(name: str) -> str:
    first, *rest = name.split("_")
    return first + "".join(part.title() for part in rest)


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    handler: str
    file: str


@dataclass
class Domain:
    """One domain, and what its modules define, which the docs then name."""

    plural: str
    singular: str
    entity: str
    fields: list[str]
    part_fields: list[str] = field(default_factory=list)
    taken: set[str] = field(default_factory=set)
    classes: list[str] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)
    methods: list[str] = field(default_factory=list)
    constants: list[str] = field(default_factory=list)
    routes: list[Route] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    components: list[str] = field(default_factory=list)
    front_names: list[str] = field(default_factory=list)
    front_files: list[str] = field(default_factory=list)


class Writer:
    """The files of the repository, and a random source for each."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def rng(self, key: str) -> random.Random:
        return random.Random(f"{SEED}:{key}")

    def write(self, path: str, lines: Sequence[str]) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(("\n".join(lines).rstrip("\n") + "\n").encode())


PY_BLOCKS = (
    "{v} = [\n    item\n    for item in {items}\n    if item.{f1}\n    and item.{f2} != settings.{setting}\n]",
    'if {record}.{f1} is None:\n    raise {error}(\n        f"{single} {{{record}.id}} has no {f1}"\n    )',
    (
        "for item in {items}:\n    if item.{f1} == {const}:\n"
        "        {v}.append(\n            {call}(\n                item,\n                {items},\n"
        "                limit=settings.{setting},\n            )\n        )\n    elif item.{f2}:\n"
        '        logger.debug(\n            "skipped %s",\n            item.id,\n        )'
    ),
    (
        '{v}.append(\n    {{\n        "id": {record}.id,\n        "{f1}": {record}.{f1},\n'
        '        "{f2}": str({record}.{f2}),\n        "at": clock.utc_now(),\n    }}\n)'
    ),
    'logger.info(\n    "{single} checked",\n    extra={{\n        "id": {record}.id,\n    }},\n)',
    "page = pagination.paginate(\n    {items},\n    size=min(limit, settings.{setting}),\n    offset=len({v}),\n)",
    (
        "try:\n    {v}.append(\n        serialization.dump(\n            {record},\n"
        '            include=("{f1}", "{f2}"),\n        )\n    )\n'
        'except KeyError as error:\n    raise errors.StaleRowError(\n        "{single} has a gap"\n    ) from error'
    ),
    "grouped = {{\n    item.{f1}: item.{f2}\n    for item in {items}\n    if item.{f1}\n}}",
    "if (\n    settings.{setting}\n    and {record}.{f1} not in {v}\n):\n    {v}.append({record}.{f2})",
    'weights = {{\n    "{f1}": 3,\n    "{f2}": 2,\n}}',
    'if len({v}) > {const}:\n    {v} = {v}[: {const}]\n    metrics.increment(\n        "{single}.truncated",\n    )',
    'label = text.slugify(\n    f"{single}-{{{record}.id}}"\n)',
    (
        "with locks.acquire(\n    label=str({record}.id),\n    seconds=settings.{setting},\n):\n"
        "    {record}.{f1} = {record}.{f2}"
    ),
)
# Said above a block, as code that people keep has it.
COMMENTS = (
    "Rows without a {f1} are left for the nightly job.",
    "The {f2} is read again here: a retry may have written it since the first read.",
    "Kept in the order the caller passed, which the screen relies on.",
    "A {single} that was archived keeps its {f1}, so it is not filtered out here.",
    "The limit is the setting and not the argument, so one caller cannot ask for everything.",
)


# Docstring prose: most lines of code that people keep are not statements, and size is judged in lines.
PROSE = (
    "Reads what it is handed and writes nothing to the session, so a caller may run it twice.",
    "The rows are the page the caller already holds; nothing is fetched again here.",
    "A row that was archived is kept, because the history screen still lists it.",
    "The order of the result is the order of the input, which the exports rely on.",
    "Anything it cannot read is left out and counted, never raised to the request.",
    "The nightly job calls it with a larger limit than a request may ask for.",
    "Two calls at once are safe: each works on rows of its own.",
)


def attributes(summary: str, fields: Sequence[str]) -> list[str]:
    lines = [f'    """{summary}', "", "    Attributes:"]
    for name in fields:
        lines += [
            f"        {name}: The {name.replace('_', ' ')} as it was last stored,",
            "            or None before that.",
        ]
    return [*lines, '    """', ""]


def docstring(rng: random.Random, summary: str, arguments: Sequence[str], margin: str) -> list[str]:
    lines = [f'"""{summary}', "", *rng.sample(PROSE, len(PROSE)), "", "Args:"]
    for name in arguments:
        lines.append(f"    {name}: What the caller of this request holds as {name.replace('_', ' ')}.")
        lines.append("        It is read once, and never written back to the session.")
    lines += ["", "Returns:", "    What the screen shows, in the order it shows it.", "", "Raises:"]
    lines += ["    StaleRowError: When two writers changed the same row.", "", "Notes:"]
    lines += [f"    {line}" for line in rng.sample(PROSE, len(PROSE))]
    lines += ["", "Example:", "    The list screen asks for one page and shows it as it comes."]
    lines += ["    The export asks again until a page comes back short.", '"""']
    return [margin + line if line else "" for line in lines]


@dataclass
class PySource:
    """One Python module being written."""

    rng: random.Random
    domain: Domain
    imports: list[str]
    calls: list[str]
    body: list[str] = field(default_factory=list)
    error: str = "errors.StaleRowError"

    def values(self) -> dict[str, str]:
        rng, single = self.rng, self.domain.singular
        f1, f2 = rng.sample(self.domain.fields, 2)
        return {
            "v": "results",
            "record": single,
            "items": self.domain.plural,
            "single": single,
            "f1": f1,
            "f2": f2,
            "setting": rng.choice(SETTINGS),
            "const": rng.choice(self.domain.constants),
            "call": rng.choice(self.calls),
            "error": self.error,
        }

    def statements(self, count: int) -> list[str]:
        out = ["results: list[Any] = []"]
        for _ in range(count):
            values = self.values()
            out += ["", f"# {self.rng.choice(COMMENTS).format(**values)}"]
            out.extend(self.rng.choice(PY_BLOCKS).format(**values).split("\n"))
        out.append("")
        if self.rng.random() < 0.02:
            out.extend(["from app.core import tracing", f'tracing.span("{self.domain.singular}", results)'])
        out.append("return results")
        return out

    def name(self) -> str:
        name = f"{self.rng.choice(VERBS)}_{self.domain.singular}_{self.rng.choice(SUBJECTS)}"
        while name in self.domain.taken:
            name = f"{name}_{self.rng.choice(SUBJECTS)}"
        self.domain.taken.add(name)
        return name

    def function(self) -> str:
        name = self.name()
        single, plural, entity = self.domain.singular, self.domain.plural, self.domain.entity
        verb, _, rest = name.partition("_")
        summary = f"{verb.title()} the {rest.replace('_', ' ')} of one {single}."
        self.body += [
            "",
            "",
            f"def {name}(",
            f"    {single}: {entity},",
            f"    {plural}: list[{entity}],",
            "    *,",
            "    limit: int = 50,",
            ") -> list[Any]:",
            *docstring(self.rng, summary, [single, plural, "limit"], "    "),
            indent("\n".join(self.statements(1 if self.rng.random() < 0.7 else 2)), "    "),
        ]
        return name

    def klass(self, name: str, methods: int) -> None:
        single, plural, entity = self.domain.singular, self.domain.plural, self.domain.entity
        self.domain.classes.append(name)
        self.body += [
            "",
            "",
            f"class {name}:",
            f'    """What the application does with {plural}."""',
            "",
            "    def __init__(self, session: Session) -> None:",
            "        self.session = session",
            "        self.seen: list[str] = []",
        ]
        for _ in range(methods):
            method = self.name()
            self.domain.methods.append(f"{name}.{method}")
            self.body += [
                "",
                f"    def {method}(",
                "        self,",
                f"        {single}: {entity},",
                f"        {plural}: list[{entity}],",
                "        limit: int = 50,",
                "    ) -> Any:",
                *docstring(self.rng, f"{method.replace('_', ' ').capitalize()}.", [single, plural, "limit"], " " * 8),
            ]
            self.body.append(indent("\n".join(self.statements(1)), "        "))

    def fill(self, lines: int) -> None:
        written = sum(chunk.count("\n") + 1 for chunk in self.body) + len(self.imports)
        while written < lines:
            before = len(self.body)
            name = self.function()
            self.domain.functions.append(name)
            written += sum(chunk.count("\n") + 1 for chunk in self.body[before:])

    def lines(self) -> list[str]:
        return [*self.imports, *self.body]


def module_length(rng: random.Random) -> int:
    return max(200, min(740, round(rng.gauss(434, 100))))


def common_imports(domain: Domain) -> list[str]:
    package = f"app.domains.{domain.plural}"
    return [
        "from typing import Any",
        "",
        "from app.core import clock, errors, locks, metrics, pagination, serialization, text",
        "from app.core.config import settings",
        "from app.core.logging import get_logger",
        f"from {package}.models import {domain.entity}, {domain.entity}Item, {domain.singular}_key, {domain.singular}_weight",
    ]


def py_source(out: Writer, domain: Domain, path: str, imports: list[str]) -> PySource:
    calls = [f"{domain.singular}_key", f"{domain.singular}_weight"]
    source = PySource(out.rng(path), domain, imports, calls)
    source.body += ["", "logger = get_logger(__name__)"]
    return source


def constants_module(out: Writer, domain: Domain) -> None:
    single = domain.singular.upper()
    path = f"backend/app/domains/{domain.plural}/constants.py"
    rng = out.rng(path)
    values = {
        "ROUTE_PREFIX": f'"/api/{domain.plural.replace("_", "-")}"',
        "ADMIN_PREFIX": f'"/api/admin/{domain.plural.replace("_", "-")}"',
    }
    for suffix in ("PAGE_LIMIT", "BATCH_LIMIT", "RETRY_LIMIT", "EXPORT_LIMIT", "HISTORY_DAYS", "NAME_LENGTH"):
        domain.constants.append(f"{single}_{suffix}")
        values[f"{single}_{suffix}"] = str(rng.randint(5, 500))
    out.write(
        path, [f'"""Fixed values of the {domain.plural} domain."""', "", *(f"{k} = {v}" for k, v in values.items())]
    )


def models_module(out: Writer, domain: Domain) -> None:
    path = f"backend/app/domains/{domain.plural}/models.py"
    rng = out.rng(path)
    entity = domain.entity
    lines = ["from datetime import datetime", "", "from pydantic import BaseModel, Field"]
    for name in (entity, f"{entity}Item", f"{entity}History", f"{entity}Settings", f"{entity}Snapshot"):
        domain.classes.append(name)
        lines += [
            "",
            "",
            f"class {name}(BaseModel):",
            f'    """A stored {domain.singular} record."""',
            "",
            "    id: str",
        ]
        if name == entity:
            fields = [*COMMON_FIELDS, *domain.fields]
        else:
            role = name.removeprefix(entity).lower()
            fields = [f"{domain.singular}_{role}_{one.removeprefix(domain.singular + '_')}" for one in domain.fields]
            domain.part_fields += fields
        for position, one in enumerate(fields):
            kind = rng.choice(["str", "int", "bool", "datetime", "list[str]", "str | None"])
            lines += [
                f"    {one}: {kind} = Field(",
                "        default=None,",
                "        description=(",
                f'            "The {one.replace("_", " ")} of a stored record, "',
                f'            "column {position} of the exports."',
                "        ),",
                "    )",
            ]
    for name in (f"{domain.singular}_key", f"{domain.singular}_weight"):
        domain.functions.append(name)
        lines += ["", "", f"def {name}(record: {entity}, *others: object, limit: int = 0) -> str:"]
        lines.append('    return f"{record.id}:{len(others)}:{limit}"')
    while len(lines) < module_length(rng):
        verb, subject = rng.choice(VERBS), rng.choice(SUBJECTS)
        name = f"{entity}{verb.title()}{subject.title()}"
        if name in domain.classes:
            continue
        domain.classes.append(name)
        fields = [f"{domain.singular}_{verb}_{subject}_{base}" for base in rng.sample(FIELDS, rng.randint(5, 12))]
        domain.part_fields += fields
        lines += ["", "", f"class {name}(BaseModel):"]
        lines += attributes(f"The {subject} of a {domain.singular} as it is {verb}ed.", fields)
        lines += [f"    {one}: str | None = None" for one in fields]
        one = rng.choice(fields)
        lines += ["", "    def describe(self) -> str:", f'        return f"{domain.singular}: {{self.{one}}}"']
    out.write(path, lines)


def plain_module(out: Writer, domain: Domain, kind: str) -> None:
    path = f"backend/app/domains/{domain.plural}/{kind}.py"
    rng = out.rng(path)
    entity = domain.entity
    lines = ["from dataclasses import dataclass", "from typing import Any"]
    names = [f"{entity}NotFoundError"] if kind == "exceptions" else []
    while len(names) < 4:
        name = (
            f"{entity}{rng.choice(SUBJECTS).title()}{kind.rstrip('s').title()}{'Error' if kind == 'exceptions' else ''}"
        )
        if name not in names and name not in domain.classes:
            names.append(name)
    for name in names:
        domain.classes.append(name)
        if kind == "exceptions":
            lines += [
                "",
                "",
                f"class {name}(Exception):",
                f'    """Raised for a {domain.singular} that cannot go on."""',
            ]
        else:
            lines += ["", "", "@dataclass", f"class {name}:", "    name: str", "    value: int = 0"]
    taken: list[str] = []
    target = module_length(rng)
    while len(lines) < target:
        name = f"{rng.choice(VERBS)}_{domain.singular}_{rng.choice(SUBJECTS)}_{kind}"
        if name in taken:
            continue
        taken.append(name)
        lines += ["", "", f"def {name}(values: list[dict[str, Any]], *, limit: int = 20) -> list[str]:"]
        lines += docstring(rng, f"The {kind} of a {domain.singular}.", ["values", "limit"], "    ")
        lines.append("    found: list[str] = []")
        first, second = rng.sample(domain.fields, 2)
        lines += [
            "    for value in values[:limit]:",
            f"        # A {first} that is empty says nothing, so the {second} is listed instead.",
            f'        if value.get("{first}"):',
            "            found.append(",
            f'                value["{first}"],',
            "            )",
            f'        elif value.get("{second}") is None:',
            "            found.append(",
            f'                "{second}",',
            "            )",
        ]
        lines.append("    return sorted(set(found))")
    domain.functions.extend(taken)
    out.write(path, lines)


def schemas_module(out: Writer, domain: Domain) -> None:
    entity = domain.entity
    path = f"backend/app/domains/{domain.plural}/schemas.py"
    source = py_source(out, domain, path, [*common_imports(domain), "from pydantic import BaseModel"])
    for suffix in ("Create", "Update", "Read", "Page", "Filter", "Export"):
        name = f"{entity}{suffix}"
        domain.classes.append(name)
        fields = source.rng.sample(domain.fields, 8)
        source.body += ["", "", f"class {name}(BaseModel):"]
        source.body += attributes(f"What a request to {suffix.lower()} a {domain.singular} holds.", fields)
        source.body += [f"    {one}: str | None = None" for one in fields]
        source.body += ["", "    def cleaned(self) -> dict[str, object]:"]
        source.body.append("        return serialization.dump(self, limit=settings.page_size)")
    source.fill(module_length(source.rng))
    out.write(path, source.lines())


def repository_module(out: Writer, domain: Domain) -> None:
    path = f"backend/app/domains/{domain.plural}/repository.py"
    imports = [*common_imports(domain), "from app.core.db import Session"]
    source = py_source(out, domain, path, imports)
    source.klass(f"{domain.entity}Repository", source.rng.randint(7, 9))
    source.fill(module_length(source.rng))
    out.write(path, source.lines())


def service_module(out: Writer, domain: Domain, earlier: list[Domain]) -> None:
    path = f"backend/app/domains/{domain.plural}/service.py"
    package = f"app.domains.{domain.plural}"
    imports = [
        *common_imports(domain),
        "from app.core.db import Session, get_session",
        f"from {package}.exceptions import {domain.entity}NotFoundError",
        f"from {package}.repository import {domain.entity}Repository",
    ]
    rng = out.rng(path + ":imports")
    others = rng.sample(earlier, min(3, len(earlier)))
    imports += [f"from app.domains.{other.plural} import service as {other.singular}_service" for other in others]
    source = py_source(out, domain, path, imports)
    source.error = f"{domain.entity}NotFoundError"
    name = f"{domain.entity}Service"
    source.klass(name, source.rng.randint(7, 9))
    source.body += [
        "",
        "",
        f"def get_{domain.singular}_service() -> {name}:",
        f"    return {name}(get_session())",
    ]
    domain.functions.append(f"get_{domain.singular}_service")
    source.fill(module_length(source.rng))
    out.write(path, source.lines())


def linked_module(out: Writer, domain: Domain, kind: str) -> None:
    path = f"backend/app/domains/{domain.plural}/{kind}.py"
    package = f"app.domains.{domain.plural}"
    imports = [
        *common_imports(domain),
        f"from {package} import constants",
        f"from {package}.schemas import {domain.entity}Read, {domain.entity}Update",
    ]
    source = py_source(out, domain, path, imports)
    source.body += ["", f"KNOWN_STATES = (constants.{domain.constants[0]}, constants.{domain.constants[1]})"]
    source.body.append(f"DEFAULT_SCHEMAS = ({domain.entity}Read, {domain.entity}Update)")
    source.fill(module_length(source.rng))
    out.write(path, source.lines())


PUBLIC_ROUTES = (
    ("get", "", "list_{plural}"),
    ("post", "", "create_{single}"),
    ("get", "/{{{single}_id}}", "read_{single}"),
    ("patch", "/{{{single}_id}}", "update_{single}"),
    ("delete", "/{{{single}_id}}", "delete_{single}"),
    ("post", "/{{{single}_id}}/archive", "archive_{single}"),
    ("get", "/{{{single}_id}}/history", "read_{single}_history"),
    ("get", "/search", "search_{plural}"),
)
ADMIN_ROUTES = (
    ("get", "/stats", "read_{single}_stats"),
    ("post", "/export", "export_{plural}"),
    ("get", "/audit", "audit_{plural}"),
    ("post", "/{{{single}_id}}/reassign", "reassign_{single}"),
    ("patch", "/{{{single}_id}}/flags", "flag_{single}"),
)


def router_routes(rng: random.Random, domain: Domain, *, admin: bool) -> list[tuple[str, str, str]]:
    table = ADMIN_ROUTES if admin else PUBLIC_ROUTES
    # The patch route stays: it is what a measurement changes.
    patch = [row for row in table if row[0] == "patch"]
    others = [row for row in table if row[0] != "patch"]
    chosen = patch + rng.sample(others, rng.randint(3, 4) if admin else rng.randint(4, 6))
    words = {"single": domain.singular, "plural": domain.plural}
    return [(m, p.format(**words), h.format(**words)) for m, p, h in table if (m, p, h) in chosen]


def router_module(out: Writer, domain: Domain, *, admin: bool) -> None:
    stem = "admin_router" if admin else "router"
    path = f"backend/app/domains/{domain.plural}/{stem}.py"
    package = f"app.domains.{domain.plural}"
    entity, single = domain.entity, domain.singular
    imports = [
        *common_imports(domain),
        "from typing import Annotated",
        "",
        "from fastapi import APIRouter, Depends",
        "",
        f"from {package}.schemas import {entity}Create, {entity}Read, {entity}Update",
        f"from {package}.service import {entity}Service, get_{single}_service",
    ]
    source = py_source(out, domain, path, imports)
    source.body += ["", "router = APIRouter()"]
    prefix = f"/api/{'admin/' if admin else ''}{domain.plural.replace('_', '-')}"
    for method, sub, handler in router_routes(source.rng, domain, admin=admin):
        domain.routes.append(Route(method.upper(), prefix + sub, handler, path))
        domain.functions.append(handler)
        args = [f"{single}_id: str"] if "{" in sub else []
        if method in ("post", "patch"):
            args.append(f"payload: {entity}{'Update' if method == 'patch' else 'Create'}")
        args.append(f"service: Annotated[{entity}Service, Depends(get_{single}_service)]")
        first, second = source.rng.sample(domain.fields, 2)
        source.body += [
            "",
            "",
            f'@router.{method}("{sub}")',
            f"def {handler}(",
            *(f"    {arg}," for arg in args),
            ") -> dict[str, object]:",
            *docstring(
                source.rng, f"{handler.replace('_', ' ').capitalize()}.", [a.split(":")[0] for a in args], "    "
            ),
            f'    logger.info("{handler}", extra={{"limit": settings.page_size}})',
            f'    found = service.session.query("{domain.plural}", order_by="{first}")',
            f'    if not found:\n        raise errors.NotFoundError("{single}")',
            f'    return {{"items": found, "{second}": clock.utc_now(), "schema": {entity}Read.__name__}}',
        ]
    source.fill(module_length(source.rng))
    out.write(path, source.lines())


def domain_backend(out: Writer, domain: Domain, earlier: list[Domain]) -> None:
    out.write(f"backend/app/domains/{domain.plural}/__init__.py", [f'"""The {domain.plural} domain."""'])
    constants_module(out, domain)
    models_module(out, domain)
    for kind in PLAIN:
        plain_module(out, domain, kind)
    schemas_module(out, domain)
    repository_module(out, domain)
    service_module(out, domain, earlier)
    router_module(out, domain, admin=False)
    router_module(out, domain, admin=True)
    for kind in LINKED:
        linked_module(out, domain, kind)
    stems = ["models", "schemas", "repository", "service", "router", "admin_router", "constants", *PLAIN, *LINKED]
    domain.files = [f"backend/app/domains/{domain.plural}/{stem}.py" for stem in stems]


CORE_CLASSES = {
    "db": "class Session:\n    def query(self, table: str, *, order_by: str = 'id') -> list[str]:\n"
    "        return [table, order_by]\n\n\ndef get_session() -> Session:\n    return Session()",
    "errors": "class StaleRowError(Exception):\n    pass\n\n\nclass NotFoundError(Exception):\n    pass",
    "logging": "def get_logger(name: str) -> logging.Logger:\n    return logging.getLogger(name)",
    "clock": "def utc_now() -> str:\n    return datetime.now(UTC).isoformat()",
    "pagination": "def paginate(items: list[Any], *, size: int, offset: int = 0) -> list[Any]:\n"
    "    return items[offset : offset + size]",
    "serialization": "def dump(value: object, **options: object) -> dict[str, object]:\n"
    "    return {'value': value, **options}",
    "text": "def slugify(value: str) -> str:\n    return value.lower().replace(' ', '-')",
    "locks": "@contextmanager\ndef acquire(*, label: str, seconds: int) -> Iterator[str]:\n    yield f'{label}:{seconds}'",
    "metrics": "def increment(name: str, *, tags: list[str]) -> None:\n    logging.getLogger(name).debug('%s', tags)",
    "tracing": "def span(name: str, value: object) -> None:\n    logging.getLogger(name).debug('%s', value)",
}
CORE_IMPORTS = [
    "import logging",
    "from collections.abc import Iterator",
    "from contextlib import contextmanager",
    "from datetime import UTC, datetime",
    "from typing import Any",
]


def core_package(out: Writer) -> None:
    out.write("backend/app/__init__.py", ['"""The application."""'])
    out.write("backend/app/core/__init__.py", ['"""What every domain uses."""'])
    out.write("backend/app/domains/__init__.py", ['"""The business domains."""'])
    settings = ["from pydantic import BaseModel", "", "", "class Settings(BaseModel):"]
    settings += [f"    {name}: int = {number}" for number, name in enumerate(SETTINGS, 3)]
    out.write("backend/app/core/config.py", [*settings, "", "", "settings = Settings()"])


def core_modules(out: Writer, area: str, domains: list[Domain]) -> None:
    """An area's helpers and where its routers are mounted. The first area's helpers are what every domain imports."""
    mark = f"{area}_" if area else ""
    for name in CORE_MODULES:
        path = f"backend/app/core/{mark}{name}.py"
        rng = out.rng(path)
        lines = [*CORE_IMPORTS, "", "from app.core.config import settings"]
        if not area:
            lines += ["", "", *CORE_CLASSES.get(name, "").split("\n")]
        target = module_length(rng)
        used: list[str] = []
        while len(lines) < target:
            helper = f"{rng.choice(VERBS)}_{rng.choice(SUBJECTS)}_{mark}{name}"
            if helper in used:
                continue
            used.append(helper)
            lines += ["", "", f"def {helper}(values: list[str], *, limit: int = 0) -> list[str]:"]
            lines += docstring(rng, f"What {name} keeps of the values.", ["values", "limit"], "    ")
            lines.append("    kept = [value.strip() for value in values if value]")
            for _ in range(rng.randint(1, 2)):
                word = rng.choice(FIELDS)
                lines += [
                    f'    if "{word}" in kept and len(kept) > settings.{rng.choice(SETTINGS)}:',
                    f'        kept = [value for value in kept if value != "{word}"]',
                    f'    kept.append(f"{word}:{{len(kept) + limit}}")',
                ]
            lines.append("    return kept[: limit or settings.page_size]")
        out.write(path, lines)
    prefixes = ['"""Where each router is mounted."""', ""]
    for domain in domains:
        plural = domain.plural.replace("_", "-")
        prefixes.append(f'{domain.plural.upper()}_PREFIX = "/api/{plural}"')
        prefixes.append(f'{domain.plural.upper()}_ADMIN_PREFIX = "/api/admin/{plural}"')
    out.write(f"backend/app/core/{mark}prefixes.py", prefixes)


def area_includes(out: Writer, area: str, domains: list[Domain]) -> tuple[list[str], list[str]]:
    """The imports and `include_router` calls of an area: 46 prefixes are names, in three forms, the others literals."""
    mark = f"{area}_" if area else ""
    includes = [(domain, admin) for domain in domains for admin in (False, True)]
    named = sorted(out.rng(f"main:{area}").sample(range(len(includes)), 46))
    imports = [f"from app.core import {mark}prefixes"]
    calls: list[str] = []
    for number, (domain, admin) in enumerate(includes):
        stem = "admin_router" if admin else "router"
        alias = f"{domain.plural}_{stem}"
        imports.append(f"from app.domains.{domain.plural}.{stem} import router as {alias}")
        constant = f"{domain.plural.upper()}{'_ADMIN' if admin else ''}_PREFIX"
        if number not in named:
            prefix = f'"/api/{"admin/" if admin else ""}{domain.plural.replace("_", "-")}"'
        elif (form := named.index(number) % 3) == 0:
            prefix = constant
            imports.append(f"from app.core.{mark}prefixes import {constant}")
        elif form == 1:
            prefix = f"{mark}prefixes.{constant}"
        else:
            module = f"{domain.plural}_constants"
            prefix = f"{module}.{'ADMIN' if admin else 'ROUTE'}_PREFIX"
            line = f"from app.domains.{domain.plural} import constants as {module}"
            if line not in imports:
                imports.append(line)
        calls.append(f'app.include_router({alias}, prefix={prefix}, tags=["{domain.plural}"])')
    return imports, calls


def main_module(out: Writer, areas: list[tuple[str, list[Domain]]]) -> None:
    imports = ["from fastapi import FastAPI", ""]
    calls: list[str] = []
    for area, domains in areas:
        more_imports, more_calls = area_includes(out, area, domains)
        imports += more_imports
        calls += more_calls
    out.write("backend/app/main.py", [*imports, "", 'app = FastAPI(title="Sample operations")', "", *calls])


def backend_project(out: Writer) -> None:
    out.write(
        "backend/pyproject.toml",
        [
            "[project]",
            'name = "sample-backend"',
            'version = "1.4.0"',
            'requires-python = ">=3.14"',
            'dependencies = ["fastapi>=0.165", "pydantic>=2.12", "uvicorn>=0.30"]',
            "",
            "[project.scripts]",
            'sample-seed = "app.core.db:get_session"',
        ],
    )
    lock = ["version = 1", 'requires-python = ">=3.14"']
    for name, version in (("fastapi", "0.165.0"), ("pydantic", "2.12.0"), ("starlette", "1.10.0")):
        lock += ["", "[[package]]", f'name = "{name}"', f'version = "{version}"']
    out.write("backend/uv.lock", lock)
    for script in ("seed_data", "export_routes", "check_migrations", "rebuild_index"):
        out.write(f"backend/scripts/{script}.py", [f'print("{script.replace("_", " ")}")'])


TS_BLOCKS = (
    "const {v} = records.filter((record) => record.{f1} && record.{f2} !== options.{f2});",
    "if (!options.{f1}) {{\n  results.push(`${{records.length}} without {f1}`);\n}}",
    (
        "for (const record of records) {{\n  if (record.{f1} === options.{f1}) {{\n"
        "    results.push(String(record.{f2} ?? record.id));\n  }} else if (record.{f2}) {{\n"
        "    results.push(`${{record.id}}:${{record.{f2}}}`);\n  }}\n}}"
    ),
    "const {v} = new Map(records.map((record) => [record.id, {{ {f1}: record.{f1}, {f2}: record.{f2} }}]));",
    "results.push(...records.map((record) => JSON.stringify({{ id: record.id, value: record.{f1} }})));",
    (
        'try {{\n  results.push(new URL(String(options.{f1} ?? "https://example.invalid")).pathname);\n'
        '}} catch (error) {{\n  results.push(error instanceof Error ? error.message : "{f2}");\n}}'
    ),
    'const {v} = records.reduce((total, record) => total + String(record.{f1} ?? "").length, 0);',
)
TAGS = ("div", "section", "article", "header", "footer", "aside")


def camel_fields(domain: Domain) -> list[str]:
    return [lower_camel(one) for one in domain.fields]


@dataclass
class TsSource:
    rng: random.Random
    domain: Domain
    lines: list[str]

    def function(self) -> str:
        entity = self.domain.entity
        name = lower_camel(f"{self.rng.choice(VERBS)}_{self.domain.singular}_{self.rng.choice(SUBJECTS)}")
        while name in self.domain.taken:
            name += self.rng.choice(SUBJECTS).title()
        self.domain.taken.add(name)
        self.lines += [
            "",
            f"export function {name}(records: {entity}[], options: Partial<{entity}> = {{}}): string[] {{",
            "  const results: string[] = [];",
        ]
        fields = camel_fields(self.domain)
        for number in range(self.rng.randint(3, 7)):
            first, second = self.rng.sample(fields, 2)
            block = self.rng.choice(TS_BLOCKS).format(v=f"step{number}", f1=first, f2=second)
            self.lines += indent(block, "  ").split("\n")
        self.lines += ["  return results.sort();", "}"]
        return name

    def fill(self, target: int) -> None:
        names: list[str] = []
        while len(self.lines) < target:
            names.append(self.function())
        self.domain.front_names.extend(names[:6])


def ts_length(rng: random.Random) -> int:
    return max(120, min(520, round(rng.gauss(274, 70))))


def ts_source(out: Writer, domain: Domain, path: str, head: list[str]) -> TsSource:
    imports = [f'import type {{ {domain.entity} }} from "@/features/{domain.plural}/types";']
    return TsSource(out.rng(path), domain, [*head, *imports])


def types_module(out: Writer, domain: Domain) -> None:
    path = f"frontend/src/features/{domain.plural}/types.ts"
    rng = out.rng(path)
    lines: list[str] = []
    names = [domain.entity]
    while len(lines) < ts_length(rng):
        lines += ["", f"export interface {names[-1]} {{", "  id: string;"]
        for one in camel_fields(domain):
            lines.append(f"  {one}?: {rng.choice(['string', 'number', 'boolean', 'string[]'])};")
        lines.append("}")
        name = f"{domain.entity}{rng.choice(VERBS).title()}{rng.choice(SUBJECTS).title()}"
        names.append(name if name not in names else f"{name}{len(names)}")
    domain.front_names.extend(names[:4])
    out.write(path, lines)


def call_name(route: Route) -> str:
    return lower_camel(route.handler)


def api_module(out: Writer, domain: Domain) -> None:
    path = f"frontend/src/features/{domain.plural}/api.ts"
    source = ts_source(out, domain, path, ['import { apiFetch } from "@/lib/api";'])
    entity = domain.entity
    for route in domain.routes:
        # Every PATCH route is called, so that changing one loses a call.
        if route.method != "PATCH" and source.rng.random() > 0.65:
            continue
        identifier = f"{lower_camel(domain.singular)}Id"
        url = route.path.replace(f"{{{domain.singular}_id}}", f"${{{identifier}}}")
        args = [f"{identifier}: string"] if "${" in url else []
        options = []
        if route.method in ("POST", "PATCH"):
            args.append(f"payload: Partial<{entity}>")
            options.append("body: JSON.stringify(payload)")
        if route.method != "GET":
            options.insert(0, f'method: "{route.method}"')
        init = f", {{ {', '.join(options)} }}" if options else ""
        quoted = f"`{url}`" if "${" in url else f'"{url}"'
        domain.front_names.append(call_name(route))
        source.lines += [
            "",
            f"export function {call_name(route)}({', '.join(args)}): Promise<{entity}> {{",
            f"  return apiFetch<{entity}>({quoted}{init});",
            "}",
        ]
    source.fill(ts_length(source.rng))
    out.write(path, source.lines)


def hooks_module(out: Writer, domain: Domain) -> None:
    path = f"frontend/src/features/{domain.plural}/hooks.ts"
    head = ['"use client";', "", 'import { useEffect, useMemo, useState } from "react";']
    source = ts_source(out, domain, path, head)
    entity = domain.entity
    for suffix in ("List", "Selection", "Draft"):
        name = f"use{entity}{suffix}"
        domain.front_names.append(name)
        first, second = source.rng.sample(camel_fields(domain), 2)
        source.lines += [
            "",
            f"export function {name}(initial: {entity}[] = []) {{",
            f"  const [records, setRecords] = useState<{entity}[]>(initial);",
            f'  const [query, setQuery] = useState("{first}");',
            f"  const visible = useMemo(() => records.filter((record) => record.{second}), [records]);",
            "  useEffect(() => {",
            "    setQuery((current) => current.trim());",
            "  }, [records]);",
            "  return { records, setRecords, query, setQuery, visible };",
            "}",
        ]
    source.fill(ts_length(source.rng))
    out.write(path, source.lines)


def component(out: Writer, domain: Domain, path: str, name: str, *, page: bool = False) -> None:
    entity = domain.entity
    head = ['"use client";', "", 'import { useState } from "react";']
    head.append(f'import {{ use{entity}List }} from "@/features/{domain.plural}/hooks";')
    source = ts_source(out, domain, path, head)
    rng = source.rng
    keyword = "export default function" if page else "export function"
    source.lines += [
        "",
        f"{keyword} {name}({{ records = [] }}: {{ records?: {entity}[] }}) {{",
        f"  const {{ visible, query, setQuery }} = use{entity}List(records);",
        "  const [open, setOpen] = useState(false);",
        "  return (",
        f'    <main className="{domain.plural}-view">',
    ]
    for _ in range(rng.randint(6, 14)):
        first, second = rng.sample(camel_fields(domain), 2)
        tag = rng.choice(TAGS)
        source.lines += [
            f'      <{tag} className="row-{first.lower()}" data-open={{open}}>',
            f"        <h3>{first} of {domain.plural}</h3>",
            "        <input value={query} onChange={(event) => setQuery(event.target.value)} />",
            "        <ul>",
            "          {visible.map((record) => (",
            f"            <li key={{record.id}} onClick={{() => setOpen(!open)}}>{{record.{first} ?? record.{second}}}</li>",
            "          ))}",
            "        </ul>",
            f"      </{tag}>",
        ]
    source.lines += ["    </main>", "  );", "}"]
    source.fill(ts_length(rng))
    out.write(path, source.lines)


def domain_frontend(out: Writer, domain: Domain) -> None:
    base = f"frontend/src/features/{domain.plural}"
    types_module(out, domain)
    api_module(out, domain)
    hooks_module(out, domain)
    for stem in FRONT_MODULES:
        path = f"{base}/{stem}.ts"
        source = ts_source(out, domain, path, [])
        source.fill(ts_length(source.rng))
        out.write(path, source.lines)
    for suffix in COMPONENTS:
        name = f"{domain.entity}{suffix}"
        domain.components.append(name)
        component(out, domain, f"{base}/components/{name}.tsx", name)
    pages = f"frontend/src/app/{domain.plural.replace('_', '-')}"
    for sub, suffix in (("", "Index"), ("/[id]", "Show"), ("/[id]/edit", "Edit"), ("/settings", "Settings")):
        component(out, domain, f"{pages}{sub}/page.tsx", f"{domain.entity}{suffix}Page", page=True)
    stems = ["types", "api", "hooks", *FRONT_MODULES]
    domain.front_files = [f"{base}/{stem}.ts" for stem in stems]
    domain.front_files += [f"{base}/components/{name}.tsx" for name in domain.components]


def shared_helpers(out: Writer, area: str) -> None:
    mark = f"{area}-" if area else ""
    for name in "dates money strings arrays forms storage analytics keyboard colors errors urls tables".split():
        for folder in ("lib", "shared", "utilities"):
            path = f"frontend/src/{folder}/{mark}{name}-helpers.ts"
            rng = out.rng(path)
            lines: list[str] = []
            taken: list[str] = []
            while len(lines) < ts_length(rng):
                helper = lower_camel(f"{rng.choice(VERBS)}_{rng.choice(SUBJECTS)}_{name}_{folder}")
                if helper not in taken:
                    taken.append(helper)
                    lines += ["", f"export function {helper}(values: string[], limit = 20): string[] {{"]
                    for _ in range(rng.randint(2, 6)):
                        word = lower_camel(rng.choice(FIELDS))
                        lines.append(f'  values = values.filter((value) => value !== "{word}").slice(0, limit);')
                    lines += ["  return values;", "}"]
            out.write(path, lines)


def frontend_project(out: Writer) -> None:
    out.write(
        "frontend/src/lib/api.ts",
        [
            "export async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {",
            "  const response = await fetch(path, {",
            "    ...init,",
            '    headers: { "Content-Type": "application/json", ...init.headers },',
            "  });",
            "  if (!response.ok) {",
            "    throw new Error(`Request failed: ${response.status}`);",
            "  }",
            "  return (await response.json()) as T;",
            "}",
        ],
    )
    scripts = ("dev", "build", "start", "lint", "typecheck", "test", "test:e2e", "format", "storybook", "analyze")
    body = ",\n".join(f'    "{name}": "next {name.split(":")[0]}"' for name in scripts)
    out.write(
        "frontend/package.json",
        [
            "{",
            '  "name": "sample-frontend",',
            '  "private": true,',
            '  "scripts": {',
            body,
            "  },",
            '  "dependencies": { "next": "^16.0.0", "react": "^19.0.0", "react-dom": "^19.0.0" }',
            "}",
        ],
    )
    out.write(
        "frontend/tsconfig.json",
        [
            "{",
            '  "compilerOptions": {',
            '    "target": "ES2022",',
            '    "lib": ["dom", "es2022"],',
            '    "strict": true,',
            '    "module": "esnext",',
            '    "moduleResolution": "bundler",',
            '    "jsx": "preserve",',
            '    "noEmit": true,',
            '    "baseUrl": ".",',
            '    "paths": { "@/*": ["./src/*"] }',
            "  },",
            '  "include": ["src"]',
            "}",
        ],
    )


MAKE_TARGETS = ("setup", "lint", "test", "typecheck", "migrate", "seed", "dev", "build", "release-check", "clean")
NPM_SCRIPTS = ("dev", "build", "lint", "typecheck", "test", "test:e2e", "format", "analyze")
HEADINGS = (
    "Overview, Data, Lifecycle, Validation, Permissions, Background work, Errors, Limits, Reading, Writing, Search, "
    "Archiving, Exports, Notifications, Caching, Testing, Rollout, Troubleshooting, Screens, Open questions"
).split(", ")

# `b`: a name no check rests on. `a`: a class, a call or a member. `p`: a path. `r`: a route. `f`: a frontend name.
SENTENCES = (
    "The {b} value follows {b}, and both are read before {b} is written.",
    "A change of {b} is copied to {b} when the nightly job runs.",
    "Set {b} only after {b} and {b} are known.",
    "Callers pass {b}; the service fills {b} and {b} itself.",
    "Support staff check {b} first, then {b}.",
    "Nothing else should write {b} or {b}.",
    "A {single} without {b} is kept out of the list until {b} arrives.",
    "Both {f} and {f} read the same {b}.",
    "When {b} is empty, {b} decides what the {single} shows.",
    "The importer maps {b} to {b} and leaves {b} alone.",
    "Sorting by {b} is stable only while {b} stays unique.",
    "An export holds {b}, {b} and {b} in that order.",
    "Do not derive {b} from {b}; they drift apart after a retry.",
    "The limit in {b} applies per {single}, not per request.",
    "Older clients still send {b}, which is read as {b}.",
    "A second write of {b} keeps the first {b}.",
    "The audit trail records {b} together with {b}.",
    "Filters combine {b} and {b} before paging.",
    "The counter for {b} resets whenever {b} changes.",
    "Only {b} is indexed, so a search by {b} scans the table.",
    "A {single} keeps its {b} after it is archived.",
    "{a} keeps {b} and {b} in step for every {single}.",
    "See {p} for how {b} and {b} are read.",
    "The rule lives in {p}, next to {b}.",
    "{r} answers with {b}, {b} and {b}.",
    "Only {a} writes {b}.",
    "Change {b} through {a}, never by hand.",
    "The cases for {b} are in {p}.",
    "Both {b} and {b} are set in {p}.",
)
# How much of the prose names code.
NAMING_SHARE = 0.147
OPENINGS = (
    "This part of the flow",
    "The list view",
    "A retry",
    "The nightly job",
    "An operator",
    "The dashboard",
    "The team that owns the domain",
    "An old record",
    "The import",
    "A failed request",
)
CLOSINGS = (
    "is deliberately small, so that a failure is easy to follow.",
    "hides records older than a quarter by default.",
    "is safe because every write names the record it changes.",
    "reviews every change to the limits.",
    "lags the database by at most one refresh.",
    "waits for the queue to drain before it reports a count.",
    "leaves the decision to the person who asked for it.",
    "never blocks a request that is already being served.",
    "is retried twice and then left for a person to look at.",
    "keeps the order in which the changes arrived.",
)


@dataclass
class Docs:
    """The docs being written. `stale` holds the references to nothing still to place."""

    out: Writer
    domains: list[Domain]
    stale: list[str]

    def slot(self, rng: random.Random, domain: Domain, kind: str) -> str:
        if kind == "single":
            return domain.singular.replace("_", " ")
        if kind == "b":
            pools = [domain.fields, domain.part_fields, domain.constants, domain.functions, domain.front_names]
            return f"`{rng.choice(COMMON_FIELDS if rng.random() < 0.05 else rng.choice(pools))}`"
        if kind == "a":
            pick = rng.randrange(3)
            if pick == 0:
                return f"`{rng.choice(domain.classes)}`"
            if pick == 1:
                return f"`{rng.choice(domain.functions)}()`"
            return f"`{rng.choice(domain.methods)}`"
        if kind == "f":
            return (
                f"`<{rng.choice(domain.components)} />`"
                if rng.random() < 0.3
                else f"`{rng.choice(domain.front_names)}`"
            )
        if kind == "p":
            return f"`{self.path(rng, domain)}`"
        route = rng.choice(domain.routes)
        return f"`{route.method} {route.path}`"

    def path(self, rng: random.Random, domain: Domain) -> str:
        pick = rng.randrange(6)
        if pick == 0:
            return rng.choice(domain.front_files)
        file = rng.choice(domain.files)
        if pick == 1:
            return file.removeprefix("backend/")
        if pick == 2:
            return f"{file.rsplit('/', 1)[0]}/"
        if pick == 3:
            return f"{file}:{rng.randint(1, 30)}"
        return file

    def sentence(self, rng: random.Random, domain: Domain) -> str:
        if rng.random() > NAMING_SHARE:
            return f"{rng.choice(OPENINGS)} {rng.choice(CLOSINGS)}"
        template = rng.choice(SENTENCES)
        parts = template.split("{")
        filled = [parts[0]]
        for part in parts[1:]:
            kind, _, after = part.partition("}")
            filled.append(self.slot(rng, domain, kind) + after)
        text = "".join(filled)
        return text[0].upper() + text[1:]

    def fence(self, rng: random.Random, domain: Domain) -> list[str]:
        directory = rng.choice(domain.files).rsplit("/", 1)[0]
        lines = [
            f"cd backend && uv run pytest {directory.removeprefix('backend/')} -q",
            f"uv run --project backend python backend/scripts/{rng.choice(['seed_data', 'export_routes'])}.py",
            f"make {rng.choice(MAKE_TARGETS)}",
            f"npm --prefix frontend run {rng.choice(NPM_SCRIPTS)}",
            f"ls {rng.choice(domain.files)} {rng.choice(domain.front_files)}",
            f"git log --oneline -- {directory} frontend/src/features/{domain.plural}",
            f"grep -rn {rng.choice(domain.constants)} {directory} {rng.choice(domain.files)}",
            f"curl -s http://localhost:8000{rng.choice(domain.routes).path}",
        ]
        chosen = rng.sample(lines, rng.randint(3, 5))
        return ["```bash", *chosen, "```"]

    def block(self, rng: random.Random, domain: Domain) -> list[str]:
        kind = rng.randrange(20)
        if kind < 10:
            return [self.sentence(rng, domain) for _ in range(rng.randint(2, 5))]
        if kind < 15:
            return [f"- {self.sentence(rng, domain)}" for _ in range(rng.randint(3, 7))]
        if kind < 17:
            rows = ["| Name | Falls back to | Meaning |", "| --- | --- | --- |"]
            for _ in range(rng.randint(3, 9)):
                name, other = rng.sample(domain.part_fields, 2)
                rows.append(f"| `{name}` | `{other}` | The {name.replace('_', ' ')} of a record. |")
            return rows
        if kind < 19:
            return self.fence(rng, domain)
        route = rng.choice(domain.routes)
        caller = rng.choice(domain.front_names)
        return [f"Send `{route.method} {route.path}` from `{caller}`; `{route.handler}` in `{route.file}` handles it."]

    def section(self, rng: random.Random, domain: Domain, heading: str) -> list[str]:
        lines = [f"## {heading}", ""]
        for _ in range(rng.randint(2, 5)):
            lines += [*self.block(rng, domain), ""]
        if self.stale:
            lines += [self.stale.pop(), ""]
        return lines

    def page(self, path: str, title: str, focus: list[Domain], target: int, links: list[str]) -> None:
        rng = self.out.rng(path)
        lines = [f"# {title}", "", self.sentence(rng, focus[0]), ""]
        lines += [f"- [{link.rsplit('/', 1)[-1].removesuffix('.md').replace('-', ' ')}]({link})" for link in links]
        lines.append("")
        number = 0
        while len(lines) < target:
            domain = focus[number * 7 % len(focus)]
            heading = f"{HEADINGS[number % len(HEADINGS)]} of {domain.plural.replace('_', ' ')}"
            lines += self.section(rng, domain, heading if number < len(HEADINGS) else f"{heading} ({number})")
            number += 1
        self.out.write(path, lines)

    def routes_page(self, path: str) -> None:
        """Every route with its method, path, handler and file."""
        rng = self.out.rng(path)
        lines = ["# Routes", "", "Every route the application serves, by domain.", ""]
        for domain in self.domains:
            lines += [f"## {domain.plural.replace('_', ' ').capitalize()}", ""]
            lines += ["| Method and path | Handler | File |", "| --- | --- | --- |"]
            lines += [f"| `{r.method} {r.path}` | `{r.handler}` | `{r.file}` |" for r in domain.routes]
            lines.append("")
            for route in domain.routes:
                lines += [f"### `{route.method} {route.path}`: {route.handler.replace('_', ' ')}", ""]
                lines.append(f"Run by `{route.handler}` in `{route.file}`.")
                lines += [self.sentence(rng, domain) for _ in range(rng.randint(0, 1))]
                lines.append("")
        while len(lines) < 4300:
            domain = rng.choice(self.domains)
            lines += self.section(rng, domain, f"Notes on {domain.plural.replace('_', ' ')} ({len(lines)})")
        self.out.write(path, lines)


DOMAIN_PAGES = ("overview", "api", "data-model", "operations", "screens")
GUIDES = """getting-started local-setup code-style reviews releases migrations localization observability security
accessibility performance testing incidents""".split()
LONG_PAGES = {
    "architecture.md": ("Architecture", 8200),
    "reference/data.md": ("Data reference", 5800),
    "reference/services.md": ("Service catalogue", 5800),
    "operations/on-call.md": ("On-call notes", 5400),
}


def stale_sentences(rng: random.Random, domains: list[Domain]) -> list[str]:
    """References to what the code does not have: a call, a path, a route, a class and a script."""
    out: list[str] = []
    for number in range(150):
        domain = rng.choice(domains)
        single, plural = domain.singular, domain.plural
        kinds = (
            f"Run `rebuild_{single}_ledger_{number}()` after the import.",
            f"The importer is `backend/app/domains/{plural}/importer_{number}.py`.",
            f"`GET /api/{plural.replace('_', '-')}-legacy/{number}` answers the old clients.",
            f"`{domain.entity}Importer{number}` reads the uploaded file.",
            f"Start it with `npm --prefix frontend run {single.replace('_', '-')}-sync-{number}`.",
        )
        out.append(kinds[number % len(kinds)])
    return out


def docs(out: Writer, area: str, domains: list[Domain], linked: Sequence[str] = ()) -> None:
    """The docs of one area, under `docs/` for the first and `docs/<area>/` for another."""
    root = f"docs/{area}" if area else "docs"
    writer = Docs(out, domains, [])
    pages: list[tuple[str, str, list[Domain], int, list[str]]] = []
    for domain in domains:
        folder = f"{root}/domains/{domain.plural.replace('_', '-')}"
        for name in DOMAIN_PAGES:
            links = [f"{other}.md" for other in DOMAIN_PAGES if other != name]
            title = f"{domain.plural.replace('_', ' ').capitalize()}: {name.replace('-', ' ')}"
            target = out.rng(f"{folder}/{name}").randint(222, 318)
            pages.append((f"{folder}/{name}.md", title, [domain], target, links))
    for number, name in enumerate(GUIDES):
        focus = domains[number::7]
        pages.append((f"{root}/guides/{name}.md", name.replace("-", " ").capitalize(), focus, 290, ["../README.md"]))
    for path, (title, target) in LONG_PAGES.items():
        pages.append((f"{root}/{path}", title, domains, target, []))
    index = [f"domains/{d.plural.replace('_', '-')}/overview.md" for d in domains]
    index += [f"guides/{name}.md" for name in GUIDES]
    index += [*LONG_PAGES, "reference/routes.md"]
    index += [f"{other}/README.md" for other in linked]
    pages.append((f"{root}/README.md", "Documentation", domains, 300, index))
    # One queue, spread over the pages, so that the findings are not all in the first ones.
    stale = stale_sentences(out.rng(f"stale:{area}"), domains)
    order = out.rng(f"order:{area}").sample(pages, len(pages))
    for number, page in enumerate(order):
        writer.stale = stale[number :: len(order)]
        writer.page(*page)
    writer.routes_page(f"{root}/reference/routes.md")


def readme(out: Writer) -> None:
    out.write(
        "README.md",
        [
            "# Sample operations",
            "",
            "An operations application: the API is served by FastAPI, the pages by Next.js.",
            "",
            "```bash",
            "make setup",
            "make dev",
            "npm --prefix frontend run dev",
            "```",
            "",
            "Start at [the documentation](docs/README.md). The application is `app` in `backend/app/main.py`,",
            "and every call of the frontend goes through `apiFetch` in `frontend/src/lib/api.ts`.",
        ],
    )


RULES = {
    "backend-routes": "backend/app/domains/*/router.py",
    "backend-services": "backend/app/domains/*/service.py",
    "backend-models": "backend/app/domains/*/models.py",
    "backend-core": "backend/app/core/**",
    "frontend-api": "frontend/src/features/*/api.ts",
    "frontend-components": "frontend/src/features/*/components/**",
    "frontend-pages": "frontend/src/app/**",
    "documentation": "docs/**",
}
SKILLS = ["add-route", "add-domain", "change-schema", "write-test", "release", "debug-job"]
AGENTS = ["backend-developer", "frontend-developer", "reviewer", "release-manager"]


def agent_page(writer: Docs, path: str, head: list[str], focus: list[Domain]) -> None:
    rng = writer.out.rng(path)
    lines = [*head]
    number = 0
    while len(lines) < 250:
        domain = focus[number % len(focus)]
        lines += writer.section(rng, domain, f"Working on {domain.plural.replace('_', ' ')} ({number})")
        number += 1
    writer.out.write(path, lines)


def agent_files(out: Writer, area: str, domains: list[Domain]) -> None:
    """The instruction files of one area: the first one's at the root, another's beside its first domain."""
    writer = Docs(out, domains, [])
    dash, mark = (f"{area}-", f"{area}_") if area else ("", "")
    folders = ["", "backend/", "frontend/"]
    if area:
        first = domains[0].plural
        folders = [f"docs/{area}/", f"backend/app/domains/{first}/", f"frontend/src/features/{first}/"]
    pages: list[tuple[str, list[str]]] = [(f"{folder}AGENTS.md", ["# Instructions", ""]) for folder in folders]
    for name, glob in RULES.items():
        scoped = glob.replace("domains/*", f"domains/{mark}*").replace("features/*", f"features/{mark}*")
        head = ["---", "paths:", f'  - "{scoped}"', "---", "", f"# {name.replace('-', ' ').capitalize()}", ""]
        pages.append((f".claude/rules/{dash}{name}.md", head))
    for skill in SKILLS:
        name = f"{dash}{skill}"
        head = ["---", f"name: {name}", f"description: How to {skill.replace('-', ' ')} in this application.", "---"]
        pages.append((f".claude/skills/{name}/SKILL.md", [*head, "", f"# {skill.replace('-', ' ').capitalize()}", ""]))
    for agent in AGENTS:
        name = f"{dash}{agent}"
        head = ["---", f"name: {name}", f"description: Takes the {agent.replace('-', ' ')} work.", "---", ""]
        pages.append((f".claude/agents/{name}.md", head))
    for number, (path, head) in enumerate(pages):
        agent_page(writer, path, head, domains[number :: len(pages)])
    for folder in folders:
        out.write(f"{folder}CLAUDE.md", ["@AGENTS.md"])


CONFIG = """\
[backend]
root = "backend"
package = "app"
app = "app.main:app"
lock = "backend/uv.lock"

[frontend]
root = "frontend"
tsconfig = "frontend/tsconfig.json"

[[frontend.clients]]
kind = "call"
module = "frontend/src/lib/api.ts"
export = "apiFetch"

[docs]
scope = ["README.md", "docs/**/*.md"]
"""


def project_files(out: Writer) -> None:
    out.write(".stack-intel/config.toml", CONFIG.splitlines())
    out.write(".gitignore", ["node_modules/", ".next/", "__pycache__/", ".venv/"])
    makefile: list[str] = []
    for target in MAKE_TARGETS:
        makefile += [f".PHONY: {target}", f"{target}:", f'\t@echo "{target}"', ""]
    out.write("Makefile", makefile)


def commit(root: Path) -> None:
    """One commit, the same on every machine: no user or system git config, so no hooks, filters or signing."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    for who in ("AUTHOR", "COMMITTER"):
        env |= {
            f"GIT_{who}_NAME": "Sample",
            f"GIT_{who}_EMAIL": "sample@example.invalid",
            f"GIT_{who}_DATE": COMMIT_DATE,
        }
    # Git reads the user's own ignore and attributes files even without a config.
    config = [f"core.excludesFile={os.devnull}", f"core.attributesFile={os.devnull}", "gc.auto=0"]
    # The commit's date is older than what git keeps in a reflog, and the hooks read it.
    config.append("gc.reflogExpire=never")
    # Git's own repacking runs on after the command and would compete with a measurement.
    config.append("maintenance.auto=false")
    options = [word for setting in config for word in ("-c", setting)]
    for args in (
        ["init", "--quiet", "--initial-branch=main", "--template="],
        ["add", "--all"],
        ["commit", "--quiet", "-m", "The sample application"],
        ["gc", "--quiet"],
    ):
        subprocess.run(["git", *options, *args], cwd=root, env=env, check=True)


def area_domains(out: Writer, area: str) -> list[Domain]:
    """Write the backend and frontend of every domain of an area."""
    domains: list[Domain] = []
    mark = f"{area}_" if area else ""
    for plural, singular in [(mark + many, mark + one) for many, one in DOMAINS]:
        fields = [f"{singular}_{base}" for base in out.rng(f"fields:{plural}").sample(FIELDS, 14)]
        domain = Domain(plural, singular, camel(singular), fields)
        domain_backend(out, domain, domains)
        domain_frontend(out, domain)
        domains.append(domain)
    return domains


def build(dest: Path, scale: int = 1) -> None:
    """Write the repository into ``dest``, a new or empty directory, and commit it. ``scale``: one of ``SCALES``."""
    if scale not in SCALES:
        raise ValueError(f"scale {scale} is none of {SCALES}")
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.iterdir()):
        raise FileExistsError(f"{dest} is not empty")
    out = Writer(dest)
    areas = [(area, area_domains(out, area)) for area in AREAS[:scale]]
    core_package(out)
    for area, domains in areas:
        core_modules(out, area, domains)
        shared_helpers(out, area)
    main_module(out, areas)
    backend_project(out)
    frontend_project(out)
    for area, domains in areas:
        docs(out, area, domains, linked=() if area else AREAS[1:scale])
        agent_files(out, area, domains)
    readme(out)
    project_files(out)
    commit(dest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("dest", type=Path, help="a new or empty directory for the repository")
    parser.add_argument("--scale", type=int, choices=SCALES, default=1, help="how many areas it holds")
    args = parser.parse_args(argv)
    try:
        build(args.dest, args.scale)
    except (FileExistsError, subprocess.CalledProcessError) as failure:
        print(f"large-repo: {failure}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
