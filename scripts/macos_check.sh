#!/bin/sh
# What only a Mac can check, with the settings of ci.yml's `mac` job; lefthook.yml runs it under the uv release.yml
# pins. It takes the working tree's tests, and builds the wheel from HEAD, which is what a push sends.
set -eu
# The one `uv run --with` made to hold the pinned uv; the project has its own.
unset VIRTUAL_ENV

export STACK_INTEL_REQUIRE_TOOLCHAIN=1 UV_PYTHON=3.14 UV_LINK_MODE=copy
# Its own environment: syncing the shared one would change it under the jobs that run beside this one.
export UV_PROJECT_ENVIRONMENT="$PWD/.venv-macos"
uv sync --locked --no-default-groups --group dev --group fastapi-live
uv run --no-sync stack-intel setup

failed=0
if [ -n "${AT_PUSH:-}" ]; then
  echo "at a push: the os_dependent tests, other than the scaling ones, did not run; landing runs them"
else
  uv run --no-sync pytest -q -n 3 --dist worksteal -m "os_dependent and not scaling" \
    --ignore=tests/test_launch_lines.py --durations=20 || failed=1
fi
# Alone: parallel workers inflate the timing ratios.
uv run --no-sync pytest -q -m "os_dependent and scaling" || failed=1
[ "$failed" -eq 0 ]

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# A clone, since the build refuses a checkout whose tracked files differ from HEAD.
git clone -q --shared --no-checkout . "$work/head"
git -C "$work/head" checkout -q --detach "$(git rev-parse HEAD)"
uv run --no-project "$work/head/scripts/build_locked.py" --out-dir "$work/dist"
sh .github/actions/wheel-smoke/smoke.sh "$work"/dist/*.whl "$work/smoke"
STACK_INTEL_TEST_WHEEL_DIR="$work/dist" uv run --no-sync pytest -q tests/test_launch_lines.py
