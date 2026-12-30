---
name: release
description: Release stack-intel to PyPI, a release candidate or a final release, or run the new-user rehearsal of a built wheel, which a change to `init` or to a hook needs too. Covers the version bump and changelog, the release pull request, the tag, the approved publish and the check of what PyPI serves.
---

# Release

`release.yml` publishes to PyPI from a `v*` tag equal to the project version, on a commit CI has passed on, once the `pypi` environment's deployment is approved. Run by hand, it publishes to TestPyPI.

It builds with `uv run scripts/build_locked.py`, which adds the `locked` extra (every runtime dependency pinned to `uv.lock`) in an export of the HEAD commit and refuses a checkout with tracked changes; never build a release with a bare `uv build`.

**Who gets it.** No line `init` writes names a version, so a release reaches every repository `init` set up with no commit there: CI on its next run, the edit hooks within the next session (SessionStart fetches it), and the MCP server and the git hooks from the run after their next one, since each runs the recorded release before its background fetch. Once a final release exists, `@latest` and the lines' version lookup take the newest final release, so a release candidate after it reaches only someone who names its version (`uvx -p 3.14 'stack-intel[locked]==<version>'`); until then each release candidate reaches everyone. So a release must hold to these rules, which no later `init` can soften:

- **New findings.** Every check that can fail where it passed before is named in the summary (step 2), since CI meets it without warning.
- **Generated regions (O14).** A change to how the `routes`, `commands`, `settings` or `env` regions render ships only with that generator returning the facts it renders and recording them as the inputs of its `.stack-intel/generated.toml` entry, as the `agents` region and the cards do. Without that, every repository holding such a region fails CI the moment the release is out.
- **The capture schema (O15).** A bump of `app_routes.SCHEMA` fails `capture --check`, and leaves every route mention `not_checked`, in each repository with `source = "capture"` until someone recaptures with the app's environment. It is a breaking change: the summary says so and names the fix, `stack-intel capture`, and step 3 recaptures the owner's repositories.
- **The Python floor (O16).** Every line asks for `-p 3.14` (or the backend's newer Python), and a repository's `-p` changes only when `init` runs there. A `requires-python` that drops a line's Python leaves the lines on the last release that supports it, and `[agents] launcher` fails outright once a final release exists. So the floor rises only after a release whose `init` writes the new `-p` has been out for as long as the owner decides. `tests/test_launcher.py` holds that `requires-python` admits `launcher.BASE`.

1. **Main holds the release.** Every pull request meant for it is merged, including the fix for every CI failure on main since `v<previous>`: a flaky test is fixed before the release, not after it.
   - The jobs that failed on main, macOS gates aside, with their runs. It reads `cancelled` runs too, since a run a newer push replaced ends so, with any other failure in it:
     `gh run list -R ADolkun/stack-intel --workflow CI --branch main --limit 1000 --created ">=$(git log -1 --format=%cI v<previous>)" --json databaseId,conclusion --jq '.[] | select(.conclusion == "failure" or .conclusion == "cancelled").databaseId' | while read -r id; do gh run view "$id" -R ADolkun/stack-intel --json databaseId,jobs --jq '.databaseId as $run | .jobs[] | select(.conclusion == "failure" and (.name | IN("test (macos-latest)", "wheel (macos-latest)", "macOS tests") | not)) | "\($run) \(.name)"' </dev/null; done`
     `gh run view <id> --log-failed` shows each. A run that ended `failure` and is not listed has only macOS jobs that did not finish, and `gh run view <id>` says why: a newer push replaced them or no Mac came (below), neither of which needs a fix, or one ran into its time limit, which does.
   - `uv run --locked python scripts/accept.py` on main's head runs every fault that reports from real repositories named, each on a made-up repository of the shape it was seen in. A release does not pass without it: each case is `right`, or its fault has an open issue and the owner said the release goes without its fix. A fault of a new report gets its case there, shown to fail on the release the report ran (`--release <version>`). The `L` cases run the hooks and commands on a large app, the Stop and edit hooks that never finished among them. They judge times, so start the run on an idle machine: under load a wrong one is `ERROR`, not judged.
   - A job on main's head that says it was "not acquired by Runner" never ran, which is common on macOS. `.github/workflows/rerun-missing-mac.yml` asks again on main's head, up to ten attempts; where it gave up or failed, `gh run rerun <run> --failed`, which runs cancelled jobs again as well as failed ones. Leave an older run alone, since re-running it cancels the newer commit's macOS jobs; a job with no runner there needs no fix.
   - Done when main's CI is green on its head, each failure has a merged fix, and no open pull request fixes something the release ships.
2. **Open the release pull request** from `chore/release-<version>`, branched from origin/main.
   - `uv version <version>`, then `uv lock`. The diff touches only the project's own version in `pyproject.toml` and `uv.lock`.
   - In `CHANGELOG.md`, `## Unreleased` becomes `## <version> - <date>`, opened by a summary paragraph.
   - **The summary names:**
     - every new way the docs check or a command can fail where it passed before: a newly checked file kind, a new finding, a stricter exit status;
     - every file the tool moved or renamed, such as a cache or a store;
     - a raised `requires-python` (see the Python floor above): every line `init` wrote with a `-p` Python it drops stays on the last release that supports it, until `init` runs again and writes a newer `-p`;
     - a bump of the capture schema (see above);
     - when to run `init` again: only when what it writes changed (a hook's shape, the workflow's action refs), since a release reaches every line by itself;
     - for 0.3.0rc7 only: repositories whose routing block and cards 0.3.0rc6 wrote have no `.stack-intel/generated.toml`, so rc7's new wording is a `stale` finding there once. Tell users to run `uvx stack-intel@latest init` (or `doc-sync`) once after upgrading; from rc7 on, the record turns a later release's wording into a note;
     - when the release turns a failing reference `ok` or `unresolved`, or stops reading it as one, that an `[[docs.ignore]]` entry written for it is now an `unused ignore entry` finding, to delete. One turned `not_checked` still uses its entry.
   - Find them in the entries and in `git diff v<previous>..origin/main --stat -- src/`. A summary that misses one is the usual no-go.
   - **The templates `init` writes.** A directory under `src/stack_intel/templates/` added since `v<previous>` holds the entries, workflow and lefthook files this release ships, and `init` replaces them with a later release's only if it knows them, so it must carry this release's version: `git mv` one named for another version to `src/stack_intel/templates/<version>`. Done when `git diff --stat v<previous> -- src/stack_intel/templates tests/templates` names no other new version and `uv run pytest tests/test_templates.py` passes.
   - The pull request's body names the merged fix for each failed run step 1 listed.
   - Done when `uv run stack-intel doc-check` passes.
3. **Run the release head's wheel on real repositories, before it merges.**
   - Build the wheel from the release branch: `uv run scripts/build_locked.py --out-dir <scratch>`.
   - In a scratch clone of each repository that uses stack-intel (the `cross-repo-pr` skill), set up what its CI sets up, the `[backend.capture] python` environment included. Run every stack-intel check it runs twice: as it runs today, and with the wheel under the launcher's own Python. For `init`'s launcher (`uvx -p 3.14 'stack-intel[locked]@latest'`), today is the latest release on PyPI and the wheel is `uvx -p 3.14 --from '<wheel>[locked]' stack-intel <command>`; for a pin, `stack-intel @ file://<wheel>` in a uv project, relocked, or `--from <wheel>` for an unlocked launcher. Diff the outputs. An error in either run leaves the step undone.
   - In both runs also take `summary` and `doc-impact --base HEAD~15`, and on the largest app the Stop hook after a page edit: pipe `{"session_id": "<new for each run>", "cwd": "<clone>", "permission_mode": "default"}` to `hook session-start`, edit the page, pipe it to `hook stop --rewake`. A command that takes longer or more memory than today's, with no changelog line, is a difference. Read every line the wheel adds against the code, explained or not.
   - When the capture schema changes, run `capture` with the wheel, check that its routes match the pinned table's, run the other checks against the new table, and keep that file for step 9.
   - A difference the changelog doesn't explain, or a false finding, is fixed in its own pull request first. Then merge main into the release branch, move the new entries into `## <version>`, recheck the summary as in step 2, and run step 1 and this step again, the rehearsal only where the fix touched `init` or a hook.
   - Run the [new-user rehearsal](#new-user-rehearsal) on the same wheel.
   - Done when the release pull request's body lists each repository's differences with the changelog entry that explains each, and the rehearsal's results.
4. **Review and merge.**
   - A reviewer checks the summary and entries against `git log v<previous>..origin/main` and gives a go on the head commit.
   - Once CI passes, merge with a merge commit pinned to that head: `gh pr merge <number> --merge --match-head-commit <head>`.
5. **Try the pipeline on TestPyPI when the release pipeline changed** (a workflow, the uv pin, the build backend).
   - Run `gh workflow run release.yml --ref main`.
   - TestPyPI skips a version it already has (`skip-existing`), so a second try needs a new version.
   - Done when `uv run scripts/verify-release.py <version> --index testpypi` exits 0.
6. **Tag the merge commit**, once CI on main has passed on it. Other pull requests may merge meanwhile: the merge commit changes the version, so no later push cancels its macOS jobs, and `gh run rerun <run> --failed` reruns a job with no runner whatever main holds by then. `git tag -a v<version> -m "stack-intel <version>" <merge commit>`, then `git push origin v<version>`.
   - The `Release` run refuses, before it builds, a commit no `ci.yml` run of its own tree succeeded on with `macOS suite (1)`, `macOS suite (2)` and `macOS wheel` passed (a pull request's run does not count), and names the missing or red check. Once CI passes, re-run that job (`gh run rerun <run> --failed`). A tagged commit that did not change the version, such as a fix merged after the release commit failed, has no macOS group of its own: where CI has no run on it, or a newer push cancelled its macOS jobs, start one with `gh workflow run ci.yml --ref v<version>`; re-running the old run would cancel the newer commit's macOS jobs. Such a fix ships in this version, so its changelog entry goes in `## <version>`: open it from a `chore/release-<version>-<what>` branch and merge it by itself, since `scripts/changelog_released.py` refuses it from any other.
7. **Approve the publish.** The tag's `Release` run waits on the `pypi` environment. Approve it once the run's `headSha` is the merge commit:
   ```sh
   gh run list --workflow release.yml --event push --branch v<version> --json databaseId,headSha,status
   gh api repos/ADolkun/stack-intel/environments --jq '.environments[] | "\(.name) \(.id)"'
   gh api -X POST repos/ADolkun/stack-intel/actions/runs/<run>/pending_deployments \
     -F 'environment_ids[]=<pypi id>' -f state=approved -f comment='<version>'
   ```
   Done when the run succeeds.
8. **Check what PyPI serves.** Done when `uv run scripts/verify-release.py <version>` exits 0. It checks the checksums, the attestations from `release.yml` in the `pypi` environment, and that the wheel runs with its dependencies from PyPI.
9. **Move the pins.** Repositories on `init`'s launcher need no pull request: the release reaches them by itself, and only a capture table step 3 regenerated is committed there. Repositories that pin stack-intel move to the release, in one pull request each, with the files step 3 regenerated (capture table, doc-sync output) and the differences it explained.
   - uv's cached index can miss a version published minutes ago: lock with `uv lock --refresh-package stack-intel`.

## New-user rehearsal

It takes 25 to 45 minutes; after a change to `init` or a hook, before it merges, run only steps 1 and 7, one clone and the steps the change touches. Never a live checkout or a push to GitHub.

1. **The wheel as a user gets it.** Build into `<scratch>/dist` of a new `mktemp -d` folder. `@latest` must pick it: newer than PyPI's, and a final number once PyPI has a final release; else `uv version` and commit in a scratch clone, and build there. In `<scratch>/env.sh`, export `UV_FIND_LINKS=<scratch>/dist` and put `UV_CACHE_DIR`, `UV_TOOL_DIR` and `STACK_INTEL_CACHE_DIR` under `<scratch>`; source it in every shell and session, so `init`'s lines run this wheel. Rebuild into a new folder: uv keeps running a number's first wheel. Done when `uvx -p 3.14 'stack-intel[locked]@latest' --version` names it.
2. **The repositories.** Fresh clones of four of the owner's (a large FastAPI and TypeScript app, one of agent skills, two without a backend) and a public one new to stack-intel, each with a bare clone on the same disk as `origin`, on a branch. Take out every stack-intel file and block (`rg --hidden -g '!.git' -il stack-intel .`), empty `lefthook.yml` of its own jobs without deleting it, and commit.
3. **`init`.** Run `init --yes`, then all it prints: uncomment what it left out and rerun, widen `[docs] scope` as it suggests, run `route-check`. Commit and push with the findings still open, then read one of each kind and narrow the scope again before clearing the rest. Check each line, config comment and finding read against the code, bar what your removal broke: true, and clear to a new user?
4. **Rename, docs left as they are:** a route the frontend calls, a file (`git mv`) and a function that docs name. `doc-impact`, `doc-check` and `route-check` name every line and call this broke, and nothing else.
5. **Commit and push.** The commit is refused; fix what it prints and commit, which then names none of those lines. With another change uncommitted and the frontend call broken, the push is refused, for what it carries only.
6. **One real session** in the large app, on a new branch from the commit that added stack-intel, Claude only: a headless `claude -p` that may edit, run git and `sed` and use the server in `.mcp.json`, keeping every hook's output. Its task, not naming stack-intel: rename a route the frontend calls, editing the backend only; move a documented file with `git mv` and `sed`; commit and push. Let git hooks run, but no test, build or project script. Judge what hooks said unasked and what the agent did.
7. **Write down** each step's time and what is wrong, unclear or slow, or a hook that stayed silent, memory included; file each fault, unless open already, with a made-up reproduction. Only a wrong result, a false finding, lost data or an unfinished command holds the release, until fixed or, as for `accept.py`, until it has an open issue and the owner lets the release go without the fix. Done when all are filed and `~/.cache/stack-intel/latest-3.14` does not name the wheel.

## A bad release

Yank it on PyPI. The lines' version lookup and `@latest` both skip yanked files, so every repository moves back to the previous release by itself, with no `init` there. Until a line's next fetch, its record still names the yanked version, and the offline lines (the hooks, the MCP server, the git hooks) keep running it from uv's cache; the fetch then records the previous release. So CI and an agent's shell move at their next run, the edit hooks within the next session, and the MCP server and the git hooks from the run after their next one. A fixed release, published later, reaches everyone the same way.

## A pinned dependency was yanked

uv refuses a yanked version even under `==`, so once a package the `locked` extra pins is yanked, that release's locked set no longer installs. The lines `init` writes then run it unlocked, with a note on standard error or a `::warning::` in CI, and `[agents] launcher` fails once a final release exists, where the routing block gives the unlocked command (before that, uv runs an older release candidate instead). Cut a patch release with a fresh lock, through the steps above; it reaches every repository on `init`'s lines by itself, with no `init` there:

- In step 2, run `uv lock --upgrade-package <name>` after `uv version <patch version>`. The diff then also moves that package (and any dependency its new version brings).
- The changelog summary names the yanked package and its old and new version, and says that repositories that pin the old release must move to the patch release; those on `init`'s lines need nothing.
- Done when the wheel job's `Check that the locked set installs on every supported platform` step passes on the release pull request.
