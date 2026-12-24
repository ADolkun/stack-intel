#!/bin/sh
# A variable left in the shell could drop a job from the run and still exit 0.
unset LEFTHOOK LEFTHOOK_EXCLUDE LEFTHOOK_CONFIG
exec uv run --locked lefthook run check --no-auto-install
