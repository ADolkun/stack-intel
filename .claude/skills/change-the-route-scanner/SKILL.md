---
name: change-the-route-scanner
description: Change what the frontend route scan answers, a new inference or client form, or a fix for a wrong, silent or UNKNOWN row. Covers the evidence a change needs before it merges.
---

# Change the route scanner

Rank answers, worst first: a row for a request that does not happen; a request with no row and no diagnostic; `UNKNOWN` or a diagnostic naming the line. The last is right wherever the method or URL cannot be proven, and often the simplest fix.

1. **Repro.** A failing test (`tests/test_route_map.py`, or beside the code changed) and a control: the nearest input whose answer must stay.
2. **Runtime oracle.** A new way of writing a wrapper is one `Piece` in `tests/combinations.py`; run `scripts/combine-wrappers.py` as `docs/development.md` shows. A form of holding or changing a value goes first into an axis of `tests/caller_matrix.py` or `tests/held_matrix.py`, whose full products `--matrix` runs against `--base`. Done when the random run exits 0 and every program the matrix names fails the same way at the base, as in `wrong (base: wrong)`.
3. **Audit.** Run `scripts/audit-routes.py` (`docs/development.md`) with `--base origin/main --head .` over real frontends. Read in this order, done when each line has a reason:
   - files newly failing analysis, and repositories only base could scan;
   - rows lost and methods that became `UNKNOWN`: a true answer given up, or a false one removed;
   - rows gained and other changed methods, each checked against its source line;
   - new, gone and reworded diagnostics, above all in files the change does not mean to touch;
   - a slower repository: profile it; one whose time is not settled: scan it again, in a corpus file of its own, with the machine idle.
4. **Gain.** An inference that turns `UNKNOWN` into an answer and gains nothing on the corpus is left out, and `docs/configuration.md` names the limit. A fix for a wrong or silent answer somebody met needs no gain.
5. **Review.** A reviewer tries to make the scan answer wrongly. Each break the change brings in becomes a test and a fix, and one that `main` has too gets an issue (`AGENTS.md`); after two rounds that break one mechanism, change the approach, for example to `UNKNOWN`.
6. **Docs.** `docs/configuration.md` says what is read and what is not; the `## Unreleased` entry says which answers move.
