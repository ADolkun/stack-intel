"""Hook runs in a subprocess whose test checks what the hook does, not when it gives up.

A run past ``hooks.GIVE_UP_S`` replies nothing and records nothing, by design, so on a loaded machine
such a test would fail on its reply. Its script starts with ``UNHURRIED``, which lifts every budget to
``BUDGET_S``; a test whose subject is the budget or the silent give-up keeps the real or a forced one.
"""

BUDGET_S = 60.0
UNHURRIED = f"from stack_intel import hooks\nhooks.GIVE_UP_S.update(dict.fromkeys(hooks.GIVE_UP_S, {BUDGET_S}))\n"
