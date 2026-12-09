---
name: release
description: Release stack-intel to PyPI, a release candidate or a final release. Covers the version bump and changelog, the release pull request, the tag, the approved publish and the check of what PyPI serves.
---

# Release

`release.yml` publishes to PyPI from a `v*` tag equal to the project version, once the `pypi` environment's deployment is approved. Run by hand, it publishes to TestPyPI.

1. **Main holds the release.** Every pull request meant for it is merged, and main's CI is green.
2. **Open the release pull request** from `chore/release-<version>`, branched from origin/main.
   - `uv version <version>`, then `uv lock`. The diff touches only the project's own version in `pyproject.toml` and `uv.lock`.
   - In `CHANGELOG.md`, `## Unreleased` becomes `## <version> - <date>`, opened by a summary paragraph.
   - **The summary names:**
     - every new way the docs check or a command can fail where it passed before: a newly checked file kind, a new finding, a stricter exit status;
     - every file the tool moved or renamed, such as a cache or a store;
     - when the release turns a failing reference `ok` or `unresolved`, or stops reading it as one, that an `[[docs.ignore]]` entry written for it is now an `unused ignore entry` finding, to delete. One turned `not_checked` still uses its entry.
   - Find them in the entries and in `git diff v<previous>..origin/main --stat -- src/`. A summary that misses one is the usual no-go.
   - Done when `uv run stack-intel doc-check` passes.
3. **Review and merge.**
   - A reviewer checks the summary and entries against `git log v<previous>..origin/main` and gives a go on the head commit.
   - Once CI passes, merge with a merge commit pinned to that head: `gh pr merge <number> --merge --match-head-commit <head>`.
4. **Rehearse on TestPyPI when the release pipeline changed** (a workflow, the uv pin, the build backend).
   - Run `gh workflow run release.yml --ref main`.
   - TestPyPI skips a version it already has (`skip-existing`), so a second rehearsal needs a new version.
   - Done when `uv run scripts/verify-release.py <version> --index testpypi` exits 0.
5. **Tag the merge commit.** `git tag -a v<version> -m "stack-intel <version>" <merge commit>`, then `git push origin v<version>`.
6. **Approve the publish.** The tag's `Release` run waits on the `pypi` environment. Approve it once the run's `headSha` is the merge commit:
   ```sh
   gh run list --workflow release.yml --event push --branch v<version> --json databaseId,headSha,status
   gh api repos/ADolkun/stack-intel/environments --jq '.environments[] | "\(.name) \(.id)"'
   gh api -X POST repos/ADolkun/stack-intel/actions/runs/<run>/pending_deployments \
     -F 'environment_ids[]=<pypi id>' -f state=approved -f comment='<version>'
   ```
   Done when the run succeeds.
7. **Check what PyPI serves.** Done when `uv run scripts/verify-release.py <version>` exits 0. It checks the checksums, the attestations from `release.yml` in the `pypi` environment, and that the wheel runs with its dependencies from PyPI.
8. **Move the pins.** Repositories that pin stack-intel move to the release, in one pull request each.
   - uv's cached index can miss a version published minutes ago: lock with `uv lock --refresh-package stack-intel`.
