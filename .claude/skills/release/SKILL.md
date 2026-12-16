---
name: release
description: Release stack-intel to PyPI, a release candidate or a final release. Covers the version bump and changelog, the release pull request, the tag, the approved publish and the check of what PyPI serves.
---

# Release

`release.yml` publishes to PyPI from a `v*` tag equal to the project version, once the `pypi` environment's deployment is approved. Run by hand, it publishes to TestPyPI.

It builds with `uv run scripts/build_locked.py`, which adds the `locked` extra (every runtime dependency pinned to `uv.lock`) in an export of the HEAD commit and refuses a checkout with tracked changes; never build a release with a bare `uv build`.

1. **Main holds the release.** Every pull request meant for it is merged, including the fix for every CI failure on main since `v<previous>`: a flaky test is fixed before the release, not after it.
   - `gh run list -R ADolkun/stack-intel --workflow CI --branch main --status failure --limit 200 --created ">=$(git log -1 --format=%cI v<previous>)"` lists the failures; `gh run view <id> --log-failed` shows each.
   - Done when main's CI is green on its head, each failure has a merged fix, and no open pull request fixes something the release ships.
2. **Open the release pull request** from `chore/release-<version>`, branched from origin/main.
   - `uv version <version>`, then `uv lock`. The diff touches only the project's own version in `pyproject.toml` and `uv.lock`.
   - In `CHANGELOG.md`, `## Unreleased` becomes `## <version> - <date>`, opened by a summary paragraph.
   - **The summary names:**
     - every new way the docs check or a command can fail where it passed before: a newly checked file kind, a new finding, a stricter exit status;
     - every file the tool moved or renamed, such as a cache or a store;
     - a raised `requires-python`: every line `init` wrote with a `-p` Python it drops stays on the last release that supports it, until `init` runs again and writes a newer `-p`;
     - when the release turns a failing reference `ok` or `unresolved`, or stops reading it as one, that an `[[docs.ignore]]` entry written for it is now an `unused ignore entry` finding, to delete. One turned `not_checked` still uses its entry.
   - Find them in the entries and in `git diff v<previous>..origin/main --stat -- src/`. A summary that misses one is the usual no-go.
   - **The templates `init` writes.** A directory under `src/stack_intel/templates/` added since `v<previous>` holds the entries and workflow this release ships, and `init` replaces them with a later release's only if it knows them, so it must carry this release's version: `git mv` one named for another version to `src/stack_intel/templates/<version>`. Done when `git diff --stat v<previous> -- src/stack_intel/templates tests/templates` names no other new version and `uv run pytest tests/test_templates.py` passes.
   - The pull request's body names the merged fix for each failed run step 1 listed.
   - Done when `uv run stack-intel doc-check` passes.
3. **Run the repositories that pin stack-intel on the release head, before it merges.** What they find ships in this release, not the next.
   - Build the wheel from the release branch: `uv run scripts/build_locked.py --out-dir <scratch>`.
   - In a scratch clone of each repository (the `cross-repo-pr` skill), set up what its CI sets up, the `[backend.capture] python` environment included. Run every stack-intel check it runs twice: on its pinned version, and with its pin pointed at the wheel (`stack-intel @ file://<wheel>` in a uv project, relocked; `--from '<wheel>[locked]'` for a `uvx 'stack-intel[locked]@X'` launcher, `--from <wheel>` for an unlocked one) under the launcher's own Python. Diff the outputs. An error in either run leaves the step undone.
   - When the capture schema changes, run `capture` with the wheel, check that its routes match the pinned table's, run the other checks against the new table, and keep that file for step 9.
   - A difference the changelog doesn't explain, or a false finding, is fixed in its own pull request first. Then merge main into the release branch, move the new entries into `## <version>`, recheck the summary as in step 2, and run step 1 and this step again.
   - Done when the release pull request's body lists each repository's differences and the changelog entry that explains each.
4. **Review and merge.**
   - A reviewer checks the summary and entries against `git log v<previous>..origin/main` and gives a go on the head commit.
   - Once CI passes, merge with a merge commit pinned to that head: `gh pr merge <number> --merge --match-head-commit <head>`.
5. **Rehearse on TestPyPI when the release pipeline changed** (a workflow, the uv pin, the build backend).
   - Run `gh workflow run release.yml --ref main`.
   - TestPyPI skips a version it already has (`skip-existing`), so a second rehearsal needs a new version.
   - Done when `uv run scripts/verify-release.py <version> --index testpypi` exits 0.
6. **Tag the merge commit.** `git tag -a v<version> -m "stack-intel <version>" <merge commit>`, then `git push origin v<version>`.
7. **Approve the publish.** The tag's `Release` run waits on the `pypi` environment. Approve it once the run's `headSha` is the merge commit:
   ```sh
   gh run list --workflow release.yml --event push --branch v<version> --json databaseId,headSha,status
   gh api repos/ADolkun/stack-intel/environments --jq '.environments[] | "\(.name) \(.id)"'
   gh api -X POST repos/ADolkun/stack-intel/actions/runs/<run>/pending_deployments \
     -F 'environment_ids[]=<pypi id>' -f state=approved -f comment='<version>'
   ```
   Done when the run succeeds.
8. **Check what PyPI serves.** Done when `uv run scripts/verify-release.py <version>` exits 0. It checks the checksums, the attestations from `release.yml` in the `pypi` environment, and that the wheel runs with its dependencies from PyPI.
9. **Move the pins.** Repositories that pin stack-intel move to the release, in one pull request each, with the files step 3 regenerated (capture table, doc-sync output) and the differences it explained.
   - uv's cached index can miss a version published minutes ago: lock with `uv lock --refresh-package stack-intel`.

## A pinned dependency was yanked

uv refuses a yanked version even under `==`, so once a package the `locked` extra pins is yanked, `uvx 'stack-intel[locked]@<version>'` no longer installs, for every repository on that release. Cut a patch release with a fresh lock, through the steps above:

- In step 2, run `uv lock --upgrade-package <name>` after `uv version <patch version>`. The diff then also moves that package (and any dependency its new version brings).
- The changelog summary names the yanked package, its old and new version, and that repositories on the old release must move to the patch release.
- Done when the wheel job's `Check that the locked set installs on every supported platform` step passes on the release pull request.
