#!/bin/sh
# smoke.sh <wheel> <venv>: install the wheel with its locked extra alone into a new venv and smoke-test it there. The
# wheel-smoke action and scripts/macos_check.sh run it; action.yml says why the wheel is named twice over.
set -eu

wheel=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
venv=$2
version=$(basename "$wheel" | cut -d- -f2)

uv venv --python 3.14 "$venv"
uv pip install --python "$venv/bin/python" --refresh-package stack-intel --no-deps --no-index \
  --find-links "$(dirname "$wheel")" "stack-intel==$version"
uv pip install --python "$venv/bin/python" --refresh-package stack-intel \
  --find-links "$(dirname "$wheel")" "stack-intel[locked]==$version"
# The smoke test first checks that the installed package is this wheel's, file by file.
"$venv/bin/python" tests/wheel_smoke.py "$wheel"
