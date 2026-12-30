---
name: change-a-check
description: Change what the docs check reports, including a new rule, a wider or narrower one, or a fix for a false or missed finding. Covers the evidence a change needs before it merges.
---

# Change a docs check rule

The docs check has zero false positives.
- A wrong finding is a bug.
- A wrong `ok` is a miss.
- When the check can't be sure, the verdict is `not_checked`.

Each `not_checked` a change adds costs recall. So a rule is as narrow as its evidence, and the evidence comes before the merge.

1. **Repro.** Build a scratch repository that shows the wrong verdict: `mktemp -d`, `git init`, a `.stack-intel/config.toml`, the files, one commit. Done when the repro is a failing test in the rule's test file.
2. **Rule and controls.** Write the narrowest rule that fixes the repro, and beside it a control: the nearest input whose true verdict is a finding. Done when every repro passes and every control still fails, each as a test.
   - A regex the rule adds runs in linear time: no repeated group whose parts can match the same text, as in `(\s*,?\s*)*`. CodeQL's `py/redos` fails the pull request otherwise.
3. **Oracle.** If the rule mirrors a tool, its verdicts must agree with the tool on the same fixtures.
   - Command runners: `tests/command_oracle.py`.
   - FastAPI routes: `tests/test_fastapi_routes_oracle.py`.
   - Done when they agree on every fixture, including the failing ones.
4. **Suite.** Fixtures all over the test suite hold verdicts, so a verdict change breaks tests far from its rule. Done when the full suite (`docs/development.md`) passes. Settle each failure one of three ways:
   - the rule is wrong: fix it;
   - the test checks a verdict the change means to move: assert the new verdict;
   - otherwise: give the test a fixture that still means what it says.

   Loosening an assertion settles nothing.
5. **Audit.** Run `uv run --locked python scripts/corpus.py`. Where a line moved, read it, then commit the text `--update` writes. Its repositories are few, it counts `not_checked` without saying which and it shows no timing, so for a rule they do not exercise, for step 6 and for the cost of step 8, run `uv run scripts/audit-verdicts.py --base origin/main --head . --corpus <corpus>` over ones that do; `--head .` checks the working tree, where a revision would miss uncommitted changes. Done when neither shows a false finding.
6. **Exposure.** The `became not_checked` line of `audit-verdicts.py` gives what the change turned `not_checked`, and its share of the references of the kinds it touched. The pull request states both.
7. **Adversarial review.** A reviewer tries to make the rule report a wrong finding.
   - Each break the change brings in becomes a test and a fix. One that `main` has too gets an issue (`AGENTS.md`).
   - When rounds keep breaking it, narrow the rule, or make the kind awareness only: `ok` or `unresolved`, never a finding. The cargo, go, just and task commands work that way.
8. **Docs and changelog.**
   - `docs/docs-check.md` says what the check now reads and what stays a blind spot.
   - The `## Unreleased` entry says whether a check can now fail where it passed before.
   - A rule that reads more of the repository has its cost measured on the corpus, and a complexity test with the `scaling` marker (`docs/development.md`).
