# Releasing

One gate, then a short list of steps. Nothing here is automated except CI; every other step is done by hand by the owner, in WSL.

## The release gate

A release needs all seven conditions below on the release commit. Conditions 4 and 5 were adopted for `0.13.0` (#454) and **stay permanently for every subsequent release**.

1. **Green CI on the release commit, every job.** The checks that must be marked **required** in the repository's branch protection (a setting of the repository that no file in it can make) are exactly four job names of `.github/workflows/ci.yml`: `lint` (Ruff + Pyright), `fast-tests`, `macos-fast-tests` and `full-tests`. Mark `contract-declaration` (`.github/workflows/contract-check.yml`, it runs on every pull request) as well. `full-tests` is the one gate of everything else: it waits for `tests` (the whole suite in six parts against the pinned ArcadeDB on Java 21 with tmux), `sqlite-tests` (the SQLite backend and `cairnmind[vec]`), `windows-fast-tests` and `windows-arcade-tests` (the fast tier and the ArcadeDB tier, excluding POSIX-only `tmux` tests, on `windows-latest` with Java 21), `coverage`, `eval-replay` (the recorded extraction evaluation), `ui-tests-and-wheel` (the cockpit bundle and the wheel) and, where they run, `server-tests` and `restore-size`, and it fails when any of them did not pass. A job may be skipped only for the reason that skips it: a pull request that changes only Markdown no test reads (`scripts/ci_scope.py` decides: a document that a test names, any `docs/*.md` (the secrets scan reads them all), `docs/evaluation/` or a fixture, runs the suite; lint, the doc-link test, the contract check and the contract-declaration still run for every pull request), and, for `server-tests` and `restore-size`, a pull request that touches none of what `scripts/ci_scope.py` lists as heavy: `src/cairnmind/storage/`, `src/cairnmind/store.py` and `src/cairnmind/config.py` (the store, the engine's errors and its pin), `src/cairnmind/scip/` and the cockpit's graph modules (the graph write and its reads), `deploy/arcadedb/`, `.github/workflows/`, `pyproject.toml`, `uv.lock`, the commands (`src/cairnmind/cli_cmds/`) and every test module, since `server-tests` runs each in a mode no other job has (#608). Those two jobs run on every push to `main` and on every such pull request, so no branch needs them started by hand, though `gh workflow run ci.yml --ref BRANCH` still starts the whole workflow. `coverage` fails when the merged coverage of all of `src/cairnmind` is under the floors in `pyproject.toml` (`[tool.cairnmind.coverage_floor]`: 92.0 % of lines and 84.5 % of branches; measured on CI before the merge of 0.13.0 it was 93.1 % of lines and 85.7 % of branches, and the 92.8 % and 85.2 % measured on 28 November 2026 were taken with report settings that left out `__main__` blocks and `pragma: no cover` lines); raise a floor when the measure has risen, and never lower it without a reason in the pull request. To run the same checks yourself: `uv run ruff check src tests scripts hatch_build.py`, `uv run pyright`, `uv run pytest -m "not arcade and not tmux"` and `uv run pytest` (see [CONTRIBUTING.md](../CONTRIBUTING.md#running-checks)). Before a release, the run of `main` for the release commit is green in every job, `server-tests` and `restore-size` included; a red job of `main` is a finding that is fixed before the release, not run again until it passes (#417, #455).
2. **Evaluations, when the release changes the knowledge agent, retrieval or extraction.** Run by hand with the local models; they are not part of CI ([EVALUATION.md](EVALUATION.md)):

   ```bash
   cairnmind eval run --report-dir DIR             # 20 recall cases
   cairnmind eval memory --report-dir DIR          # extraction, portable transfer, cited recall
   cairnmind eval extraction --report-dir DIR      # what extraction proposes from conversations
   cairnmind eval repository . --report-dir DIR    # questions about this repository
   ```

   Exit code 0 is passed, 1 failed, 3 `not_run`, which is never a pass. Record the results in the release pull request (CONTRIBUTING asks for this for such changes), and in [EVALUATION.md](EVALUATION.md) or [evaluation/RESULTS.md](evaluation/RESULTS.md) when they are figures the release states. A release that touches none of these areas has nothing to run; the 0.9.0 release notes say that its recall results were not repeated.
3. **The hand-off pilot.** [pilot/README.md](../pilot/README.md) prepares a fresh repository for a Codex, Claude Code, fresh Codex hand-off. It needs your own WSL2, a GPU, Ollama and both clients signed in. It runs the local evaluation first, then three real sessions, then compaction, restart and `stale` checks. Its section "Measurements and pass criteria" says when it passes: the real models pass the evaluation, the three sessions restore consistent states backed by sources, real tests and the review are recorded, and the compaction, restart and `stale` checks give the expected results. It sets no numeric threshold beyond the evaluation's own. It keeps its reports in a directory outside the repository, and the repository does not say where the outcome is written down, so state it in the release pull request.
4. **A whole manual trial from nothing and an upgrade from the previous release (#454).** Before every release, run both a clean installation from nothing and an upgrade from the previous published release with real data on the supported platforms (WSL/native Windows and macOS), following the published documents step by step (for `0.13.0`, together with the two-machine measurements of #225, #266, #362, #363, #371 and #372). Testers that drive the terminal can do this; for 0.10.0 it was 65 steps in three parts, which found 42 product defects that the automated tests did not; 39 were fixed in #152 to #158 and the rest deferred to #160 and #161. A finding counts only when a second run reproduces it. Each confirmed finding is fixed before the release, or deferred in writing with an issue. State the result in the release pull request: the steps run, the findings, how many were fixed and how many deferred.
5. **Two consecutive dry rounds of attacks on the core (#454).** After every open pull request of the milestone is merged, run independent adversarial attack rounds against the core: the store and the single-writer rule, backup and restore, indexing and the code graph, upgrading from the previous release, a person's acts and what an agent may not do without them, and answer refusals. Every finding becomes an issue of the milestone and is fixed, which resets the counter to zero. Tagging requires **two consecutive rounds with zero findings in the core**. Record each round's scope, attacks and outcome on the milestone's release-gate issue.
6. **Contract fixtures up to date ([STABLE_CONTRACT.md](STABLE_CONTRACT.md), #249).** Every frozen CLI `--json` and MCP tool example matches the release commit, and every previously published release's upgrade and legacy-file fixtures pass.
7. **Product website install commands and static build verified (#251).** `uv run pytest tests/test_website_sync.py` confirms every install command and measured figure on the product website (`website/`) matches [INSTALL.md](INSTALL.md), `README.md`, [EVALUATION.md](EVALUATION.md) and [evaluation/RESULTS.md](evaluation/RESULTS.md) and that `website/` remains excluded from `.whl` and `.tar.gz` release archives; `cd website && npm ci && npm run build && npm run verify` confirms the static HTML, `/docs/` render, SEO metadata, JSON-LD, `robots.txt`, `llms.txt` and accessibility checks pass.

## Major release gate (1.0.0, #159)

In addition to the standard gate above, a major release (`1.0.0` and later `X.0.0` releases) requires a wider manual qualification run on a clean installation from the release candidate:

1. **Full updated checklist:** the manual trial checklist in [RELEASE_CHECKLIST_1_0.md](RELEASE_CHECKLIST_1_0.md), updated for every feature added since `0.10.0`, run end to end.
2. **Unscripted exploratory round with ten isolated testers:** ten independent testers run concurrently on isolated instances (each with its own data directory, database engine, service ports, tmux sessions and project, never touching the owner's data), given only the release candidate and its documentation, covering ten distinct areas:
   1. installation, `cairnmind try`, embedded SQLite (`--backend sqlite`), ArcadeDB (native and Docker), and lossless migration (`cairnmind migrate`);
   2. terminal workspace panels, keyboard handling, and the local Web Cockpit (`cairnmind ui`, `--read-only`, `--mock`, loopback session auth and CSRF protection);
   3. sessions, resume packets, and hand-off;
   4. plans, stages, task verification gates, and serverless `cairnmind scan`;
   5. the built-in agent, MCP tools, and `memory_remote_classes` sensitivity boundaries;
   6. memory (`ask`, `remember`, review, `impact`, portable snapshots, and the opt-in CPU NLI verifier `cairnmind ask --verifier nli`, #585);
   7. external clients over MCP (`cairnmind mcp --client external`, `cairnmind mcp generate`, `cairnmind mcp test-connection`, anchored vs. degraded external evidence #624, and `cairnmind-recorder`);
   8. the command line from the documentation (every documented command and option) and observability (#810: [OBSERVABILITY.md](OBSERVABILITY.md), structured `text`/`json` logging, Prometheus `/metrics`, OTLP export, and `audit.jsonl`);
   9. Polish locale (`pl`), narrow terminals, and Web Cockpit responsive layout;
   10. a hostile user (invalid input, interrupted operations, killed processes, forged person acts, and read-only/CSRF mutation probes).
3. **Every documented command and option** executed once and compared against the documentation.
4. **Every supported platform** (Linux, Windows via WSL2 and native Windows 10/11, and macOS on Apple silicon) exercised in a real terminal by a person.
5. **Reproduce and resolve:** a finding counts only after an independent second run reproduces it (testers also check the kernel log before reporting an OOM/crash under load). Under the 21 November 2026 rule (#250), **every confirmed defect blocks `1.0.0`**: no confirmed defect may be deferred across `1.0.0`, and every confirmed defect must be fixed, tagged as the next release candidate (`rc2`, `rc3`, ...), and reset the 7-day freeze clock. Attach the completed [RELEASE_CHECKLIST_1_0.md](RELEASE_CHECKLIST_1_0.md) sign-off and full report (steps run, findings, reproduction evidence, and fixes) to the release pull request.

## Release candidate and freeze (1.0.0, #250)

Before tagging `1.0.0-rc1`, complete two pre-RC prerequisites:

- **Consolidation freeze:** freeze new product surfaces (storage backends, UI surfaces, agent providers, and code-graph indexers) until live model evaluations, the Codex -> Claude Code -> Codex hand-off pilot, and clean wheel installations with bundled `cairnmind/ui_dist/` (`CAIRNMIND_BUILD_UI=1`) complete cleanly on the consolidated baseline.
- **ArcadeDB `26.12.1` pin bump (#590, 6 December 2026 decision):** bump the pinned ArcadeDB version from `26.11.1` to `26.12.1` (upstream HTTP fix `ArcadeData/arcadedb#14568` closing `#14296`) in `deploy/arcadedb/Dockerfile` and `src/cairnmind/config.py`, rebuild and re-pin `ghcr.io/piotrwozn/cairnmind-arcadedb` by digest, and verify under full CI before cutting `1.0.0-rc1` and `1.0.0`.

A major release is never published straight from a passing build. It goes through a release candidate and a freeze:

1. **Publish `X.0.0-rc1`** as a GitHub pre-release (`--prerelease`), installable via [Pre-releases (release candidates)](INSTALL.md#pre-releases-release-candidates) and upgradeable via [Pre-releases and release candidates](UPGRADING.md#pre-releases-and-release-candidates).
2. **Freeze rules:** from `rc1` onward, **only defect fixes** are merged, with no new features and no refactoring.
3. **Qualification during the freeze:** the major release gate (#159: [RELEASE_CHECKLIST_1_0.md](RELEASE_CHECKLIST_1_0.md), ten-tester exploratory round, upgrade trial from `0.13.0`, newcomer trial) runs on the candidate while the owner uses it daily.
4. **7-day zero-defect rule:** the freeze ends only after **7 consecutive days with zero confirmed blocking defects**. Blocking means **any confirmed defect** (any finding reproduced a second time). Every confirmed defect is fixed, tagged as the next candidate (`rc2`, `rc3`, ...), and **resets the 7-day clock**.
5. **Final tag and owner sign-off:** the owner decides when the freeze has passed. Final `X.0.0` is built and published from the **exact commit of the last release candidate, unchanged**.

## Steps

As done for 0.9.0 (#66, which changed `pyproject.toml`, `src/cairnmind/__init__.py`, `uv.lock`, `CHANGELOG.md` and the docs). For release candidates, use PEP 440 versioning in `pyproject.toml`, `src/cairnmind/__init__.py` and `uv.lock` (for example `1.0.0rc1` alongside Git tag `v1.0.0-rc1`, which produces `cairnmind-1.0.0rc1-py3-none-any.whl` and `cairnmind-1.0.0rc1.tar.gz`).

1. **Release pull request.** Set the version in `pyproject.toml`, `src/cairnmind/__init__.py` and the `cairnmind` entry of `uv.lock`. Turn the `Unreleased` heading of `CHANGELOG.md` into the version heading. Update the docs that name the version (README, INSTALL, UPGRADING), and the supported versions in `SECURITY.md`: the new minor or major version `Yes`, the one before it `Security fixes only`, older `No`. Check the gate on the pull request. The owner merges it.
2. **Build from the merge commit.** Only tracked files go into the artifacts, so build from an archive, not from the working directory. Node.js 22+ is used at build time (`CAIRNMIND_BUILD_UI=1`) so the wheel bundles `cairnmind/ui_dist/` and end users never need Node.js. In WSL, in a clone with the merge commit checked out (`VERSION=1.0.0rc1` for `v1.0.0-rc1`, or `VERSION=1.0.0` for final `v1.0.0`):

   ```bash
   VERSION=X.Y.Z          # e.g. 1.0.0rc1 for v1.0.0-rc1, or 1.0.0 for final v1.0.0
   TAG=v$VERSION          # use v1.0.0-rc1 for release-candidate Git tags
   COMMIT=$(git rev-parse HEAD)
   rm -rf /tmp/cairnmind-$VERSION && mkdir /tmp/cairnmind-$VERSION
   git archive "$COMMIT" | tar -x -C /tmp/cairnmind-$VERSION
   cd /tmp/cairnmind-$VERSION
   CAIRNMIND_BUILD_UI=1 uv build   # dist/cairnmind-$VERSION-py3-none-any.whl (with cairnmind/ui_dist/) and .tar.gz
   python3 -c "import zipfile; z=zipfile.ZipFile('dist/cairnmind-$VERSION-py3-none-any.whl'); assert 'cairnmind/ui_dist/index.html' in z.namelist()"
   cd dist
   sha256sum cairnmind-$VERSION-py3-none-any.whl cairnmind-$VERSION.tar.gz > SHA256SUMS
   ```
3. **Publish.** Write the release notes (those of 0.9.0 have Highlights, Install or upgrade, Known limits and a link to the changelog). Pass `--prerelease` for release candidates (`v1.0.0-rc1`), and omit `--prerelease` when publishing final `v1.0.0` from the last passing candidate's `$COMMIT`:

   ```bash
   # Pre-release candidate example (TAG=v1.0.0-rc1, VERSION=1.0.0rc1):
   gh release create "$TAG" --repo piotrwozn/cairnmind --target "$COMMIT" \
     --prerelease --title "Cairnmind $VERSION" --notes-file NOTES.md \
     cairnmind-$VERSION-py3-none-any.whl cairnmind-$VERSION.tar.gz SHA256SUMS

   # Stable release (omit --prerelease; for 1.0.0, use the last passing RC's exact $COMMIT):
   gh release create "vX.Y.Z" --repo piotrwozn/cairnmind --target "$COMMIT" \
     --title "Cairnmind X.Y.Z" --notes-file NOTES.md \
     cairnmind-$VERSION-py3-none-any.whl cairnmind-$VERSION.tar.gz SHA256SUMS
   ```

   The v0.9.0 release has exactly these three assets. Downloads are verified with `sha256sum -c SHA256SUMS`.

   **The database on another host (#68, #225).** The notes of 0.11.0 said that it was checked locally: one machine, a loopback address or a relay for the network. The notes of the release that includes #225 say instead that it was checked between two machines, once, on 22 November 2026 (the figures and what failed are in [DEPLOYMENT.md](DEPLOYMENT.md#two-installations-and-one-store-what-a-trial-between-two-machines-showed)), and name what was not checked: a model server on another computer, the published image (the trial built its own) and Docker Desktop (it used Colima), indexing after every file changed, a service with models on over the network (#363), more than one run of anything, and `restore` over the connection, which failed (#362). Remove from that sentence what a later trial covers, and no more; the open issues of the trial (#362, #371, #373, #365, #363) stay in Known limits until each is fixed.
4. **Record the release's contract fixtures (#249).** Right after publishing, capture the frozen store, export, backup, portable snapshot and published memory fixtures from the built release wheel and add them to `main` in a follow-up PR so CI upgrades and file-compatibility tests cover `X.Y.Z`:

   ```bash
   uv run python scripts/build_release_fixtures.py --version "$VERSION" --wheel "dist/cairnmind-$VERSION-py3-none-any.whl"
   ```

## The database image

The image of `deploy/arcadedb` is published to `ghcr.io/piotrwozn/cairnmind-arcadedb` by the workflow `Database image` (`.github/workflows/database-image.yml`), for linux/amd64 and linux/arm64, tagged with the pinned ArcadeDB version. It is run by hand, from main only, when the pinned ArcadeDB version or anything under `deploy/arcadedb` changes:

```bash
gh workflow run database-image.yml --repo piotrwozn/cairnmind --ref main
```

The summary of the run gives the digest (`sha256:...`). A later run with the same tag moves the tag, so anything that must name one exact image names it by digest. The release notes of a release that publishes the image name it as `ghcr.io/piotrwozn/cairnmind-arcadedb@sha256:...`, the digest `src/cairnmind/config.py` pins. The first run creates the package as private; the owner makes it public once, in the package's settings on GitHub.

## Upgrades

Since 0.8.0 an upgrade is a backup and the installer, plus `cairnmind install` for each project when the files it writes into a project changed ([UPGRADING.md](UPGRADING.md)). The host runtime gate exists only in the frozen 0.7.2 to 0.8.0 updater attached to the v0.8.0 release; its tooling is not in this repository. No host qualification is part of the gate.
