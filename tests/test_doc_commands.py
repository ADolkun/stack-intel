"""The commands a code span or shell line runs (``doc_commands``): one row per
runner form of the plan's runner appendix, with the verdict it gives.

``check`` resolves to ok or missing; ``unproven`` is ok when the name is
defined and not_checked otherwise; ``unchecked`` is not_checked without a
lookup; ``skipped`` is a placeholder or a wildcard. A form that runs nothing
the repository defines gives no mention.
"""

from __future__ import annotations

import pytest

from stack_intel.doc_commands import command_mentions, fence_command_mentions

Row = tuple[str, str, str | None, str]


def _mentions(text: str) -> list[Row]:
    return [(m.runner, m.name, m.directory, m.verdict) for m in command_mentions(text)]


NPM: list[tuple[str, list[Row]]] = [
    ("npm run build", [("npm", "build", None, "check")]),
    ("npm run-script build", [("npm", "build", None, "check")]),
    ("npm rum build", [("npm", "build", None, "check")]),
    ("npm urn build", [("npm", "build", None, "check")]),
    ("npm test", [("npm", "test", None, "check")]),
    ("npm t", [("npm", "test", None, "check")]),
    ("npm tst", [("npm", "test", None, "check")]),
    ("npm stop", [("npm", "stop", None, "check")]),
    ("npm start", [("npm", "start", None, "check")]),
    ("npm run start", [("npm", "start", None, "check")]),
    ("npm restart", []),
    ("npm run restart", []),
    ("npm run env", []),
    ("npm run build --if-present", [("npm", "build", None, "unproven")]),
    ("npm run build -w web", [("npm", "build", None, "unchecked")]),
    ("npm -w web run build", [("npm", "build", None, "unchecked")]),
    ("npm run build --workspace=web", [("npm", "build", None, "unchecked")]),
    ("npm run build --workspaces", [("npm", "build", None, "unchecked")]),
    ("npm run build -ws", [("npm", "build", None, "unchecked")]),
    ("npm --silent run build", [("npm", "build", None, "check")]),
    ("npm run build -- --watch", [("npm", "build", None, "check")]),
    ("npm run build --prefix web", [("npm", "build", "web", "check")]),
    ("npm run build --prefix=web/", [("npm", "build", "web", "check")]),
    ("npm --prefix ./web test", [("npm", "test", "web", "check")]),
    ("npm run build --prefix", [("npm", "build", None, "check")]),
    ("npm install", []),
    ("npm ci", []),
    ("npm run", []),
    ("npm run -- build", []),
    ("npm run-all build", []),
    ("npm-run-all build", []),
    ("./npm run build", []),
    ("npm.cmd run build", []),
    ("npm run <script>", [("npm", "<script>", None, "skipped")]),
    ("npm run $TARGET", [("npm", "$TARGET", None, "skipped")]),
    ("npm run build:*", [("npm", "build:*", None, "skipped")]),
    ("npm run ...", [("npm", "...", None, "skipped")]),
]

PNPM: list[tuple[str, list[Row]]] = [
    ("pnpm run build", [("pnpm", "build", None, "check")]),
    ("pnpm run-script build", [("pnpm", "build", None, "check")]),
    ("pnpm build", [("pnpm", "build", None, "unproven")]),
    ("pnpm test", [("pnpm", "test", None, "unproven")]),
    ("pnpm t", [("pnpm", "test", None, "unproven")]),
    ("pnpm start", [("pnpm", "start", None, "check")]),
    ("pnpm run start", [("pnpm", "start", None, "check")]),
    ("pnpm run --if-present build", [("pnpm", "build", None, "unproven")]),
    ("pnpm run build --if-present", [("pnpm", "build", None, "check")]),
    ("pnpm -r run build", [("pnpm", "build", None, "unchecked")]),
    ("pnpm --filter web run build", [("pnpm", "build", None, "unchecked")]),
    ("pnpm --filter=web build", [("pnpm", "build", None, "unchecked")]),
    ("pnpm -w run build", [("pnpm", "build", None, "unchecked")]),
    ("pnpm -C web run build", [("pnpm", "build", "web", "check")]),
    ("pnpm --dir web run build", [("pnpm", "build", "web", "check")]),
    ("pnpm run /^build:.*/", [("pnpm", "/^build:.*/", None, "unchecked")]),
    ("pnpm install", []),
    ("pnpm i", []),
    ("pnpm exec vitest", []),
    ("pnpm dlx create-vite", []),
    ("pnpm restart", []),
    ("pnpm run", []),
]

YARN_BUN: list[tuple[str, list[Row]]] = [
    ("yarn run build", [("yarn", "build", None, "unproven")]),
    ("yarn build", [("yarn", "build", None, "unproven")]),
    ("yarn test", [("yarn", "test", None, "unproven")]),
    ("yarn start", [("yarn", "start", None, "unproven")]),
    ("yarn --cwd web build", [("yarn", "build", "web", "unproven")]),
    ("yarn workspace web run build", [("yarn", "build", None, "unchecked")]),
    ("yarn workspace web build", [("yarn", "build", None, "unchecked")]),
    ("yarn workspaces foreach -A run build", [("yarn", "build", None, "unchecked")]),
    ("yarn", []),
    ("yarn install", []),
    ("yarn add react", []),
    ("yarn dlx create-vite", []),
    ("yarn run", []),
]

BUN: list[tuple[str, list[Row]]] = [
    ("bun run build", [("bun", "build", None, "unproven")]),
    ("bun dev", [("bun", "dev", None, "unproven")]),
    ("bun feedback", [("bun", "feedback", None, "unproven")]),
    ("bun run --silent dev", [("bun", "dev", None, "unproven")]),
    ("bun run --if-present dev", [("bun", "dev", None, "unproven")]),
    ("bun --cwd web run dev", [("bun", "dev", "web", "unchecked")]),
    ("bun --cwd=web run dev", [("bun", "dev", "web", "unproven")]),
    ("bun --cwd web dev", [("bun", "dev", "web", "unproven")]),
    ("bun run --cwd web dev", [("bun", "dev", "web", "unproven")]),
    ("bun --env-file .env run dev", [("bun", "dev", None, "unchecked")]),
    ("bun --elide-lines 5 run dev", [("bun", "dev", None, "unchecked")]),
    ("bun --port 3000 run dev", [("bun", "dev", None, "unchecked")]),
    ("bun --silent run dev", [("bun", "dev", None, "unproven")]),
    ("bun --silent --env-file=.env run dev", [("bun", "dev", None, "unproven")]),
    ("bun --env-file=.env --cwd web run dev", [("bun", "dev", "web", "unchecked")]),
    ("bun --env-file=.env run dev", [("bun", "dev", None, "unproven")]),
    ("bun --env-file .env dev", [("bun", "dev", None, "unproven")]),
    ("bun run --env-file .env dev", [("bun", "dev", None, "unproven")]),
    ("bun --elide-lines 5 dev", [("bun", "dev", None, "unproven")]),
    ("bun --config bunfig.toml dev", []),
    ("bun -c bunfig.toml -r ./setup.ts run dev", []),
    ("bun --port 3000 dev", [("bun", "dev", None, "unproven")]),
    ("bun --foo run dev", [("bun", "dev", None, "unchecked")]),
    ("bun --filter a t", [("bun", "t", None, "unchecked")]),
    ("bun -F a t", [("bun", "t", None, "unchecked")]),
    ("bun --filter=a t", [("bun", "t", None, "check")]),
    ("bun run --filter a t", [("bun", "t", None, "check")]),
    ("bun --cwd install dev", [("bun", "dev", "install", "unchecked")]),
    ("bun run --if-present ./x", [("bun", "x", None, "unchecked")]),
    ("bun --if-present ./x", [("bun", "x", None, "unchecked")]),
    ("bun --inspect dev", [("bun", "dev", None, "unchecked")]),
    ("bun --inspect=9229 dev", [("bun", "dev", None, "unproven")]),
    ("bun --filter web dev", [("bun", "dev", None, "check")]),
    ("bun --filter=web dev", [("bun", "dev", None, "check")]),
    ("bun -F web dev", [("bun", "dev", None, "check")]),
    ("bun run --filter web dev", [("bun", "dev", None, "check")]),
    ("bun run -F web -F api dev", [("bun", "dev", None, "check")]),
    ("bun run --silent --filter web dev", [("bun", "dev", None, "check")]),
    ("bun run --filter '*' dev", [("bun", "dev", None, "check")]),
    ("bun run --filter '@w/*' dev", [("bun", "dev", None, "check")]),
    ("bun run --filter ./packages/a dev", [("bun", "dev", None, "check")]),
    ("bun run --filter './packages/*' dev", [("bun", "dev", None, "check")]),
    ("bun run --filter ./packages/a/ dev", [("bun", "dev", None, "check")]),
    ("bun --filter web run dev", [("bun", "dev", None, "unchecked")]),
    ("bun --workspaces run dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter packages/a dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter '*a' dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter '@w/a*' dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter '{a,b}' dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter '!web' dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter 'web...' dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter '...web' dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter 'web^...' dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter ./ dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter ./packages dev", [("bun", "dev", None, "check")]),
    ("bun run --filter './packages/**' dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter ./packages/../x dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter web --if-present dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter web --env-file .env dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --filter web --parallel a b", [("bun", "a", None, "unchecked"), ("bun", "b", None, "unchecked")]),
    ("bun run --workspaces build", [("bun", "build", None, "check")]),
    ("bun --workspaces lint", [("bun", "lint", None, "check")]),
    ("bun lint", [("bun", "lint", None, "unproven")]),
    ("bun compile", [("bun", "compile", None, "unproven")]),
    ("bun --no-script lint", [("bun", "lint", None, "unproven")]),
    ("bun --no-script compile ./cli.ts", [("bun", "compile", None, "unproven")]),
    ("bun --no-script --if-present compile", [("bun", "compile", None, "unproven")]),
    ("bun --cwd nope --no-script lint", [("bun", "lint", "nope", "unproven")]),
    ("bun --cwd nope lint", [("bun", "lint", "nope", "unproven")]),
    ("bun --cwd web --no-script lint", [("bun", "lint", "web", "unproven")]),
    ("bun --no-script dev", [("bun", "dev", None, "unchecked")]),
    ("bun run --no-script lint", [("bun", "lint", None, "unchecked")]),
    ("bun --no-script --filter web lint", [("bun", "lint", None, "unchecked")]),
    ("bun --no-script --aot lint", [("bun", "lint", None, "unchecked")]),
    ("bun --aot dev", [("bun", "dev", None, "unchecked")]),
    ("bun --workspaces build", []),
    ("bun --filter web build", []),
    ("bun run --workspaces --if-present build", [("bun", "build", None, "unchecked")]),
    ("bun run --workspaces --filter web build", [("bun", "build", None, "unchecked")]),
    ("bun run --parallel a b", [("bun", "a", None, "unproven"), ("bun", "b", None, "unproven")]),
    ("bun run --sequential a b", [("bun", "a", None, "unproven"), ("bun", "b", None, "unproven")]),
    ("bun --parallel lint test", [("bun", "lint", None, "unproven"), ("bun", "test", None, "unproven")]),
    ("bun run --parallel 'build:*'", [("bun", "build:*", None, "skipped")]),
    ("bun run --parallel a -- --flag", [("bun", "a", None, "unproven")]),
    ("bun run --parallel --workspaces a b", [("bun", "a", None, "unchecked"), ("bun", "b", None, "unchecked")]),
    ("bun run build:*", [("bun", "build:*", None, "skipped")]),
    ("bun run", []),
    ("bun run --", []),
    ("bun run -- build", []),
    ("bun", []),
    ("bun --version", []),
    ("bun -v", []),
    ("bun -e 'console.log(1)'", []),
    ("bun --print 1", []),
    ("bun -e", []),
    ("bun --port", []),
    ("bun run --define", []),
    ("bun --cwd web", []),
    ("bun index.ts", [("bun", "index.ts", None, "check")]),
    ("bun run index.ts", [("bun", "index.ts", None, "check")]),
    ("bun ./x", [("bun", "x", None, "check")]),
    ("bun run ./x", [("bun", "x", None, "check")]),
    ("bun --cwd web ./x", [("bun", "x", "web", "check")]),
    ("bun --env-file .env ./x", [("bun", "x", None, "check")]),
    ("bun --foo ./x", [("bun", "x", None, "unchecked")]),
    ("bun --filter web ./x", [("bun", "x", None, "unchecked")]),
    ("bun src/main.ts", []),
    ("bun run ./scripts/seed", []),
    ("bun run /abs/x.ts", []),
    ("bun run src/main.ts", []),
    ("bun run data.sql", []),
    ("bun run test.unit", []),
    ("bun test", []),
    ("bun test src/a.test.ts", []),
    ("bun install", []),
    ("bun x", []),
    ("bun x vite", [("bunx", "vite", None, "unchecked")]),
    ("bun x --bun vite dev", [("bunx", "vite", None, "unchecked")]),
    ("bunx vite", [("bunx", "vite", None, "unchecked")]),
    ("bunx --bun vite", [("bunx", "vite", None, "unchecked")]),
    ("bunx create-vite@latest app", [("bunx", "create-vite@latest", None, "unchecked")]),
    ("bunx", []),
    ("bunx <tool>", [("bunx", "<tool>", None, "unchecked")]),
]
# The commands bun 1.4.5 runs itself, so that a script of the same name is not run by `bun <name>`. Bun 1.5.0 adds
# `lint` and `compile`, which a script of that name wins over (`bun_built_in`).
BUN_BUILT_INS = """run test check fmt x exec repl install i add a remove rm update outdated audit dedupe prune link
unlink publish patch pm info why build init create c upgrade help completions ci getcompletes discord whoami login
logout""".split()

NODE: list[tuple[str, list[Row]]] = [
    ("node --run dev", [("node", "dev", None, "check")]),
    ("node --run dev -- --port 3000", [("node", "dev", None, "check")]),
    ("node --env-file .env --run dev", [("node", "dev", None, "check")]),
    ("node --env-file=.env --run dev", [("node", "dev", None, "check")]),
    ("node --env-file-if-exists .env --run dev", [("node", "dev", None, "check")]),
    ("node --watch --run dev", [("node", "dev", None, "unchecked")]),
    ("node --run dev --watch", [("node", "dev", None, "check")]),
    ("node --import ./setup.js --run dev", [("node", "dev", None, "unchecked")]),
    ("node --foo --run dev", [("node", "dev", None, "unchecked")]),
    ("node --run <script>", [("node", "<script>", None, "skipped")]),
    ("node --run build:*", [("node", "build:*", None, "skipped")]),
    ("cd web && node --run dev", [("node", "dev", "web", "check")]),
    ("node --run", []),
    ("node app", [("node", "app", None, "check")]),
    ("node ./app", [("node", "app", None, "check")]),
    ("node app.js", [("node", "app.js", None, "check")]),
    ("node app.js --run dev", [("node", "app.js", None, "check")]),
    ("node srv", [("node", "srv", None, "check")]),
    ("node -r ./setup.js app", [("node", "app", None, "check")]),
    ("node --require ./setup.js --import x app", [("node", "app", None, "check")]),
    ("node --env-file .env app.js", [("node", "app.js", None, "check")]),
    ("node --watch --enable-source-maps app.js", [("node", "app.js", None, "check")]),
    ("node --max-old-space-size=4096 app.js", [("node", "app.js", None, "check")]),
    ("node --inspect app.js", [("node", "app.js", None, "check")]),
    ("node --foo app.js", [("node", "app.js", None, "unchecked")]),
    ("node -- app.js", [("node", "app.js", None, "check")]),
    ("cd web && node app.js", [("node", "app.js", "web", "check")]),
    ("node $ENTRY", [("node", "$ENTRY", None, "skipped")]),
    ("node src/app.js", []),
    ("node ./src/app.js", []),
    ("node ../app.js", []),
    ("node /opt/app.js", []),
    ("node ~/app.js", []),
    ("node", []),
    ("node -", []),
    ("node .", []),
    ("node inspect app.js", []),
    ("node -e 'console.log(1)'", []),
    ("node -p 1", []),
    ("node --eval 1", []),
    ("node --test", []),
    ("node --test src/a.test.js", []),
    ("node --version", []),
    ("node -v", []),
    ("node --help", []),
    ("node --check app.js", []),
]

UV: list[tuple[str, list[Row]]] = [
    ("uv run pytest", [("uv", "pytest", None, "check")]),
    ("uv run pytest -x tests/", [("uv", "pytest", None, "check")]),
    ("uv run --no-sync pytest", [("uv", "pytest", None, "check")]),
    ("uv run --python 3.14 pytest", [("uv", "pytest", None, "check")]),
    ("uv run --extra dev pytest", [("uv", "pytest", None, "check")]),
    ("uv --directory web run tool", [("uv", "tool", "web", "check")]),
    ("uv run --directory web tool", [("uv", "tool", "web", "check")]),
    ("uv run --directory=web tool", [("uv", "tool", "web", "check")]),
    ("uv run python -m http.server", [("uv", "python", None, "check")]),
    ("uv run x.py", [("uv", "x.py", None, "check")]),
    ("uv run ./x", [("uv", "x", None, "check")]),
    ("uv run --no-sync x.py --flag", [("uv", "x.py", None, "check")]),
    ("uv run <tool>", [("uv", "<tool>", None, "skipped")]),
    ("uv run --with rich x.py", [("uv", "x.py", None, "unchecked")]),
    ("uv run --with-requirements r.txt x.py", [("uv", "x.py", None, "unchecked")]),
    ("uv run --from pkg tool", [("uv", "tool", None, "unchecked")]),
    ("uv run --script x.py", [("uv", "x.py", None, "unchecked")]),
    ("uv run --isolated tool", [("uv", "tool", None, "unchecked")]),
    ("uv run --package api tool", [("uv", "tool", None, "unchecked")]),
    ("uv run --project web tool", [("uv", "tool", None, "unchecked")]),
    ("uv run --no-project tool", [("uv", "tool", None, "unchecked")]),
    ("uv run --foo tool", [("uv", "tool", None, "unchecked")]),
    ("uvx ruff check", [("uv", "ruff", None, "unchecked")]),
    ("uvx --from httpie http", [("uv", "httpie", None, "unchecked")]),
    ("uvx", []),
    ("uv run scripts/x.py", []),
    ("uv run ./scripts/x.py", []),
    ("uv run -m pytest", []),
    ("uv run --module pytest", []),
    ("uv run --help", []),
    ("uv run -- pytest", []),
    ("uv run", []),
    ("uv", []),
    ("uv sync", []),
    ("uv pip install -e .", []),
    ("uv add rich", []),
    ("uv tool install ruff", []),
]

MAKE: list[tuple[str, list[Row]]] = [
    ("make", []),
    ("make lint", [("make", "lint", None, "check")]),
    ("gmake lint", [("make", "lint", None, "check")]),
    ("make lint test", [("make", "lint", None, "check"), ("make", "test", None, "check")]),
    ("make test V=1", [("make", "test", None, "check")]),
    ("make -C tools lint", [("make", "lint", "tools", "check")]),
    ("make -Ctools lint", [("make", "lint", "tools", "check")]),
    ("make --directory=tools lint", [("make", "lint", "tools", "check")]),
    ("make --directory tools lint", [("make", "lint", "tools", "check")]),
    ("make -C a -C b lint", [("make", "lint", "a/b", "check")]),
    ("make -j 4 test", [("make", "test", None, "check")]),
    ("make -j test", [("make", "test", None, "check")]),
    ("make -j4 test", [("make", "test", None, "check")]),
    ("make -l 2.5 test", [("make", "test", None, "check")]),
    ("make --jobs=4 test", [("make", "test", None, "check")]),
    ("make -sk test", [("make", "test", None, "check")]),
    ("make -s -k --no-print-directory test", [("make", "test", None, "check")]),
    ("make -Otarget test", [("make", "test", None, "check")]),
    ("make --output-sync=line test", [("make", "test", None, "check")]),
    ("make -f other.mk test", [("make", "test", None, "unchecked")]),
    ("make --file=other.mk test", [("make", "test", None, "unchecked")]),
    ("make --makefile other.mk test", [("make", "test", None, "unchecked")]),
    ("make -I include test", [("make", "test", None, "unchecked")]),
    ("make --include-dir=include test", [("make", "test", None, "unchecked")]),
    ("make --eval='x: ; @true' x", [("make", "x", None, "unchecked")]),
    ("make -o prep test", [("make", "test", None, "unchecked")]),
    ("make -W src.c test", [("make", "test", None, "unchecked")]),
    ("make -E 'X = 1' test", [("make", "test", None, "unchecked")]),
    ("make -Z test", [("make", "test", None, "unchecked")]),
    ("make --frobnicate test", [("make", "test", None, "unchecked")]),
    ("make -- test", [("make", "test", None, "check")]),
    ("make --help", []),
    ("make -v", []),
    ("make --version", []),
    ("make <target>", [("make", "<target>", None, "skipped")]),
    ("make $(TARGET)", [("make", "$(TARGET)", None, "skipped")]),
]

MISE: list[tuple[str, list[Row]]] = [
    ("mise run build", [("mise", "build", None, "check")]),
    ("mise r build", [("mise", "build", None, "check")]),
    ("mise tasks run build", [("mise", "build", None, "check")]),
    ("mise run build --release", [("mise", "build", None, "check")]),
    ("mise run build ::: lint", [("mise", "build", None, "check"), ("mise", "lint", None, "check")]),
    ("mise run build arg ::: lint -- x", [("mise", "build", None, "check"), ("mise", "lint", None, "check")]),
    ("mise backend:test", [("mise", "backend:test", None, "check")]),
    ("mise //backend:test", [("mise", "//backend:test", None, "check")]),
    ("mise :test", [("mise", ":test", None, "check")]),
    ("mise -C backend run test", [("mise", "test", "backend", "check")]),
    ("mise --cd backend run test", [("mise", "test", "backend", "check")]),
    ("mise run -C backend test", [("mise", "test", "backend", "check")]),
    ("mise -q run test", [("mise", "test", None, "check")]),
    ("mise -vy run test", [("mise", "test", None, "check")]),
    ("mise --yes run test", [("mise", "test", None, "check")]),
    ("mise run --force test", [("mise", "test", None, "unchecked")]),
    ("mise --jobs=4 run test", [("mise", "test", None, "unchecked")]),
    ("mise run node:web#build", [("mise", "node:web#build", None, "unchecked")]),
    ("mise run ./scripts/build.sh", [("mise", "./scripts/build.sh", None, "unchecked")]),
    ("mise run ../build.sh", [("mise", "../build.sh", None, "unchecked")]),
    ("mise services/api:serve", [("mise", "services/api:serve", None, "check")]),
    ("mise run 'test:*'", [("mise", "test:*", None, "skipped")]),
    ("mise run 'test:**'", [("mise", "test:**", None, "skipped")]),
    ("mise run test:?", [("mise", "test:?", None, "skipped")]),
    ("mise run {a,b}", [("mise", "{a,b}", None, "skipped")]),
    ("mise //...:install", [("mise", "//...:install", None, "skipped")]),
    ("mise //projects/...:build", [("mise", "//projects/...:build", None, "skipped")]),
    ("mise run <task>", [("mise", "<task>", None, "skipped")]),
    ("mise run", []),
    ("mise install", []),
    ("mise use node@26", []),
    ("mise exec -- node -v", []),
    ("mise test", []),
]

LINES: list[tuple[str, list[Row]]] = [
    ("cd web && npm run build", [("npm", "build", "web", "check")]),
    ("(cd web && npm test)", [("npm", "test", "web", "check")]),
    ("cd . && npm test", [("npm", "test", "", "check")]),
    ("cd web && npm ci && npm run build", [("npm", "build", "web", "check")]),
    ("cd web; make lint", [("make", "lint", "web", "check")]),
    ("cd web | make lint", [("make", "lint", "web", "check")]),
    ("cd web && cd ui && npm run build", [("npm", "build", "web/ui", "check")]),
    ("(cd web && npm test) && npm run build", [("npm", "test", "web", "check"), ("npm", "build", None, "check")]),
    ("cd web && npm run build --prefix ui", [("npm", "build", "web/ui", "check")]),
    ("cd web && make -C ui lint", [("make", "lint", "web/ui", "check")]),
    ("cd .. && npm run build", [("npm", "build", None, "unproven")]),
    ("cd $APP && cd web && npm run build", [("npm", "build", None, "unproven")]),
    ("cd && npm run build", [("npm", "build", None, "unproven")]),
    ("npm run build --prefix ../other", [("npm", "build", None, "unproven")]),
    ("make -C /opt/app lint", [("make", "lint", None, "unproven")]),
    (
        "npm run a && npm run b; npm test | cat",
        [("npm", "a", None, "check"), ("npm", "b", None, "check"), ("npm", "test", None, "check")],
    ),
    ("$ npm ci && npm run build", [("npm", "build", None, "check")]),
    ("sudo npm run build", [("npm", "build", None, "check")]),
    ("sudo -E make install", [("make", "install", None, "check")]),
    ("CI=1 make test", [("make", "test", None, "check")]),
    ("time make test", [("make", "test", None, "check")]),
    ("make lint # and the tests", [("make", "lint", None, "check")]),
    ("make lint 2>&1 | tee log", [("make", "lint", None, "check")]),
    ("make lint > lint.log 2> errors.log", [("make", "lint", None, "check")]),
    ("make lint >lint.log < /dev/null", [("make", "lint", None, "check")]),
    ("make $(cat goals.txt) lint", [("make", "$(cat goals.txt)", None, "skipped"), ("make", "lint", None, "check")]),
    ("echo make lint", []),
    ('git commit -m "make lint pass; npm run deploy"', []),
    ("# make lint", []),
]

JUST: list[tuple[str, list[Row]]] = [
    ("just build", [("just", "build", None, "check")]),
    ("just build test", [("just", "build", None, "check"), ("just", "test", None, "check")]),
    ("cd web && just dev", [("just", "dev", "web", "check")]),
    ("just web/dev", [("just", "dev", "web", "check")]),
    ("just -f other build", [("just", "build", None, "unchecked")]),
    ("JUST_JUSTFILE=x just build", [("just", "build", None, "unchecked")]),
    ("just --list", []),
    ("just <recipe>", [("just", "<recipe>", None, "skipped")]),
]
TASK: list[tuple[str, list[Row]]] = [
    ("task build", [("task", "build", None, "check")]),
    ("task build lint", [("task", "build", None, "check"), ("task", "lint", None, "check")]),
    ("cd web && task dev", [("task", "dev", "web", "check")]),
    ("task -d web dev", [("task", "dev", None, "unchecked")]),
    ("TASK_TEMP_DIR=x task build", [("task", "build", None, "unchecked")]),
    ("task --list", []),
    ("task.name", []),
]


@pytest.mark.parametrize(
    ("text", "expected"), [*NPM, *PNPM, *YARN_BUN, *BUN, *NODE, *UV, *MAKE, *MISE, *JUST, *TASK, *LINES]
)
def test_command_mentions(text: str, expected: list[Row]) -> None:
    assert _mentions(text) == expected


def test_a_command_cut_short_after_any_word_still_parses() -> None:
    """Prose cuts commands short, as in "check it with `bun -e`": an option
    that takes a value can be the last word.
    """
    for text, _ in [*NPM, *PNPM, *YARN_BUN, *BUN, *NODE, *UV, *MAKE, *MISE, *JUST, *TASK, *LINES]:
        words = text.split(" ")
        for end in range(1, len(words)):
            command_mentions(" ".join(words[:end]))


def test_the_text_runs_from_the_runner_to_the_end_of_its_command() -> None:
    assert [m.text for m in command_mentions("$ cd web && npm run build -- --watch # dev")] == [
        "npm run build -- --watch"
    ]
    assert [m.text for m in command_mentions("make lint test && echo ok")] == ["make lint test", "make lint test"]


@pytest.mark.parametrize(
    ("text", "built_in"),
    [
        ("bun lint", "optional"),
        ("bun compile", "optional"),
        ("bun --no-script lint", "forced"),
        ("bun --no-script compile", "forced"),
        ("bun run lint", None),
        ("bun run compile", None),
        ("bun dev", None),
        ("bun --workspaces lint", None),
        ("bun --parallel lint test", None),
        ("bun --foo lint", None),
    ],
)
def test_bun_lint_and_compile_may_be_the_built_in_of_bun_1_5(text: str, built_in: str | None) -> None:
    assert {m.bun_built_in for m in command_mentions(text)} == {built_in}


def test_a_make_command_line_records_the_variables_it_sets() -> None:
    (mention,) = command_mentions("make deploy ENV=prod DRY_RUN:=1")
    assert mention.overrides == frozenset({"ENV", "DRY_RUN"})


def test_every_unproven_or_unchecked_form_says_why() -> None:
    rows = [text for text, expected in [*NPM, *PNPM, *YARN_BUN, *BUN, *NODE, *UV, *MAKE, *MISE] if expected]
    for text in rows:
        for mention in command_mentions(text):
            assert (mention.reason is None) == (mention.verdict == "check"), text


def _fence(text: str) -> list[tuple[int, str, str, str]]:
    return [(offset, m.name, m.verdict, m.text) for offset, m in fence_command_mentions(text.split("\n"))]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("make -j8 \\\n  build", [(0, "build", "check", "make -j8 build")]),
        ("make build \\\n  V=1", [(0, "build", "check", "make build V=1")]),
        ("npm run \\\n  build", [(0, "build", "check", "npm run build")]),
        ("mise run \\\n  build", [(0, "build", "check", "mise run build")]),
        ("make lint\nmake test", [(0, "lint", "check", "make lint"), (1, "test", "check", "make test")]),
        (
            "$ make help\nmake build    Build the app\nmake test     Run the tests",
            [(0, "help", "check", "make help")],
        ),
        ("# make install\nmake: Nothing to be done", []),
        ("% make lint\nmake[1]: Entering directory", [(0, "lint", "check", "make lint")]),
        ("# install\nmake install", [(1, "install", "check", "make install")]),
        (
            "make build    - build the app",
            [
                (0, "build", "unproven", "make build    - build the app"),
                (0, "-", "skipped", "make build    - build the app"),
                (0, "build", "unproven", "make build    - build the app"),
                (0, "the", "unproven", "make build    - build the app"),
                (0, "app", "unproven", "make build    - build the app"),
            ],
        ),
        ("cat <<EOF > x.sh\nmake deploy\nEOF\nmake lint", [(3, "lint", "check", "make lint")]),
        ("cat <<-'END'\n\tmake deploy\n\tEND\nmake lint", [(3, "lint", "check", "make lint")]),
        ("cat <<< 'make deploy'\nmake lint", [(1, "lint", "check", "make lint")]),
        (
            "git clone https://example.com/tool && cd tool\nmake install",
            [(1, "install", "unproven", "make install")],
        ),
        ("(cd web && npm ci)\nmake lint", [(1, "lint", "check", "make lint")]),
        (
            "(cd web; pushd x; popd) && make lint\nmake test",
            [(0, "lint", "check", "make lint"), (1, "test", "check", "make test")],
        ),
        ("(cd web &&\nnpm ci)\nmake lint", [(2, "lint", "unproven", "make lint")]),
        ("(cd web &&\nnpm run build)", [(1, "build", "unproven", "npm run build")]),
        ("(cd a\nmake y", [(1, "y", "unproven", "make y")]),
        ("(cd a && (cd b)\nmake y", [(1, "y", "unproven", "make y")]),
        ("{ cd a; }\nmake y", [(1, "y", "unproven", "make y")]),
        ("{ cd a; make x; }\nmake y", [(0, "x", "check", "make x"), (1, "y", "unproven", "make y")]),
        ("{ make x; }", [(0, "x", "check", "make x")]),
        ("mkdir build && cd build\nmake", []),
        ("cd web\nnpm run build", [(1, "build", "unproven", "npm run build")]),
        ("pushd web\nmake lint\npopd", [(1, "lint", "unproven", "make lint")]),
    ],
)
def test_fence_command_mentions(text: str, expected: list[tuple[int, str, str, str]]) -> None:
    assert _fence(text) == expected


def test_an_export_on_an_earlier_fence_line_sets_the_variable_for_make() -> None:
    ((_, mention),) = fence_command_mentions(["export PREFIX=x", "make x-build"])
    assert mention.overrides == frozenset({"PREFIX"})


def test_an_export_in_a_subshell_left_open_stays_set_on_later_lines() -> None:
    ((_, mention),) = fence_command_mentions(["(export PREFIX=x &&", "make x-build)"])
    assert mention.overrides == frozenset({"PREFIX"})


@pytest.mark.parametrize(
    ("lines", "overridden"),
    [
        (["(export PREFIX=x)", "make x-build"], False),
        (["(export PREFIX=x); make x-build"], False),
        (["(export PREFIX=x && cd web); make x-build"], False),
        (["(export PREFIX=x && make x-build)"], True),
        (["export PREFIX=x", "(export OTHER=y)", "make x-build"], True),
        (["export PREFIX=x", "(export PREFIX=y); make x-build"], True),
    ],
    ids=["later-line", "later-command", "with-cd", "inside", "before-and-after", "outer-survives"],
)
def test_an_export_inside_a_subshell_ends_with_it(lines: list[str], overridden: bool) -> None:
    ((_, mention),) = fence_command_mentions(lines)
    assert ("PREFIX" in mention.overrides) is overridden


@pytest.mark.parametrize(
    ("text", "overrides", "verdict"),
    [
        ("PREFIX=x make x-build", {"PREFIX"}, "check"),
        ("env PREFIX=x make x-build", {"PREFIX"}, "check"),
        ("make -e x-build", {"-e"}, "check"),
        ("MAKEFLAGS=-r make foo", set(), "unchecked"),
        ("make MAKEFILES=x.mk foo", set(), "unchecked"),
    ],
)
def test_variables_a_make_command_sets(text: str, overrides: set[str], verdict: str) -> None:
    (mention,) = command_mentions(text)
    assert mention.verdict == verdict
    if verdict == "check":
        assert mention.overrides == overrides


@pytest.mark.parametrize(
    ("text", "verdict"),
    [
        ("npm run --loglevel warn build", "unchecked"),
        ("npm run --loglevel=warn build", "unchecked"),
        ("npm --silent run build", "check"),
        ("npm run build --loglevel warn", "check"),
        ("pnpm run --reporter silent build", "unchecked"),
        ("pnpm --workspace-concurrency 2 run build", "unchecked"),
        ("pnpm run build --filter web", "unchecked"),
        ("pnpm run build -r", "unchecked"),
        ("npm_config_if_present=true npm run build", "unproven"),
        ("MISE_CONFIG_FILE=x.toml mise run build", "unchecked"),
        ("MISE_ENV=ci mise run build", "check"),
    ],
)
def test_options_and_variables_that_leave_a_name_uncertain(text: str, verdict: str) -> None:
    assert [m.verdict for m in command_mentions(text)] == [verdict]


@pytest.mark.parametrize(
    ("text", "environments"),
    [
        ("mise run deploy", set()),
        ("MISE_ENV=production mise run deploy", {"production"}),
        ("MISE_ENV=a,b mise run deploy", {"a", "b"}),
        ("mise -E production run deploy", {"production"}),
        ("mise --env=ci run deploy", {"ci"}),
        ("MISE_ENV=staging mise -E production run deploy", {"production"}),
    ],
)
def test_the_mise_environments_a_command_selects(text: str, environments: set[str]) -> None:
    (mention,) = command_mentions(text)
    assert (mention.verdict, mention.environments) == ("check", environments)


def test_an_exported_mise_env_selects_the_environment_for_later_lines() -> None:
    ((_, mention),) = fence_command_mentions(["export MISE_ENV=ci", "mise run deploy"])
    assert mention.environments == {"ci"}


@pytest.mark.parametrize("text", ["MISE_ENV=$TARGET mise run deploy", "mise -E $ENV run deploy"])
def test_a_mise_environment_that_is_not_literal_is_unchecked(text: str) -> None:
    assert [m.verdict for m in command_mentions(text)] == ["unchecked"]


@pytest.mark.parametrize(
    ("text", "directory"),
    [("npm run wbuild -C web", "web"), ("npm -C web run wbuild", "web"), ("npm --prefix=web run wbuild", "web")],
)
def test_npm_reads_C_as_prefix(text: str, directory: str) -> None:
    assert [(m.name, m.directory) for m in command_mentions(text)] == [("wbuild", directory)]


@pytest.mark.parametrize(
    ("text", "name"),
    [('make te"st"', "test"), ("make 'te'st", "test"), ('make "a b"c', "a bc"), ("make a\\ b", "a b")],
)
def test_quoted_segments_join_as_the_shell_joins_them(text: str, name: str) -> None:
    assert [m.name for m in command_mentions(text)] == [name]


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ('make MSG="a \\"b\\" c" deploy', ["deploy"]),
        ('make CFLAGS="-DX=\\"1\\"" all', ["all"]),
        ("make X='a\\' all", ["all"]),
    ],
)
def test_a_backslash_escapes_a_quote_inside_double_quotes_only(text: str, names: list[str]) -> None:
    assert [m.name for m in command_mentions(text)] == names


@pytest.mark.parametrize(
    ("text", "names"),
    [("make a\\", ["a"]), ("make a\\\\", ["a\\"]), ("make a\\\\\\", ["a\\"])],
)
def test_a_trailing_backslash_run_is_read_by_its_parity(text: str, names: list[str]) -> None:
    assert [m.name for m in command_mentions(text)] == names


def test_a_quoted_dash_is_still_an_option() -> None:
    assert command_mentions("make '-bb'") == []
    assert [m.name for m in command_mentions("make '-s' lint")] == ["lint"]


@pytest.mark.parametrize(
    ("text", "directory", "verdict"),
    [
        ("npm run build -sC web", "web", "check"),
        ("npm -sC web run build", "web", "check"),
        ("npm run build -Cs web", None, "unchecked"),
    ],
)
def test_a_short_flag_bundle_with_C_names_the_prefix(text: str, directory: str | None, verdict: str) -> None:
    assert [(m.directory, m.verdict) for m in command_mentions(text)] == [(directory, verdict)]


@pytest.mark.parametrize(
    ("text", "verdict", "reason"),
    [
        ("npm test --coverage", "check", None),
        ("npm run lint --fix", "check", None),
        (
            "npm run x --if-pres",
            "unchecked",
            "--if-pres may abbreviate an npm option that changes which script runs or whether a missing one fails",
        ),
        (
            "npm run x --ws",
            "unchecked",
            "--ws may abbreviate an npm option that changes which script runs or whether a missing one fails",
        ),
        (
            "npm run x --pre",
            "unchecked",
            "--pre may abbreviate an npm option that changes which script runs or whether a missing one fails",
        ),
        (
            "npm run --loglevel x build",
            "unchecked",
            "--loglevel is an option the docs check does not know, so the name after it is not certain",
        ),
        ("pnpm run build --foo", "check", None),
        (
            "pnpm --foo run build",
            "unchecked",
            "--foo is an option the docs check does not know, so the name after it is not certain",
        ),
    ],
)
def test_long_options_before_and_after_the_name(text: str, verdict: str, reason: str | None) -> None:
    assert [(m.verdict, m.reason) for m in command_mentions(text)] == [(verdict, reason)]


def test_a_backslash_at_the_end_of_the_input_is_dropped() -> None:
    assert [m.name for m in command_mentions("make all\\")] == ["all"]
    assert [m.name for _, m in fence_command_mentions(["make lint", "make all\\"])] == ["lint", "all"]


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("make build \\", [("build", "check")]),
        ("npm run \\", []),
    ],
)
def test_a_trailing_backslash_is_not_a_name(text: str, names: list[tuple[str, str]]) -> None:
    assert [(m.name, m.verdict) for m in command_mentions(text)] == names


def test_a_hash_line_in_a_console_fence_is_a_comment_not_a_prompt() -> None:
    lines = ["# make sure the server is up", "$ make deploy", "# npm run lint first"]
    assert [(offset, m.name) for offset, m in fence_command_mentions(lines)] == [(1, "deploy")]


def test_a_heredoc_without_a_space_is_skipped() -> None:
    assert fence_command_mentions(["cat<<EOF > x.sh", "make deploy", "EOF"]) == []


@pytest.mark.parametrize("text", ["make $'a\\nb'", 'make $"loc"', "make a$'b'", "npm run $'x'", "mise run a$'b'"])
def test_ansi_c_and_locale_quoting_are_skipped(text: str) -> None:
    assert [m.verdict for m in command_mentions(text)] == ["skipped"]
