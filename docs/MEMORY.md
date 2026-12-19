# Project memory

## Portable project memory

A full snapshot in `.memory/cairnmind/` carries one project's memory together with the repository: conversations and the exact source content, findings, plans, tasks, checkpoints, revisions and links. Saving and importing do not require Ollama. The memory panel offers preview, save, import check, import and auto-save settings; the same operations are available from the CLI. Merely detecting the files loads nothing.

```bash
cairnmind memory snapshot my-app --preview
cairnmind memory snapshot my-app
cairnmind memory auto my-app --enable --interval-minutes 15
cairnmind memory status my-app
cairnmind memory auto my-app --disable
```

Auto-save is off by default. When enabled, it saves changed memory while the service is running, including after the terminal UI is closed. It keeps the five most recent snapshots and shares identical objects between them. It does not run models, make commits or push anything to GitHub. Full conversations may contain private information: review the export before adding `.memory/cairnmind/` to the repository. Machine configuration, authentication files and configured keys are not exported; the content of saved conversations is not automatically anonymized. Measured snapshot timings at 1,000 and 10,000 synthetic records are recorded in [evaluation/RESULTS.md](evaluation/RESULTS.md#memory-snapshot-at-size-169).

On a second machine, after installing Cairnmind and cloning the repository:

```bash
cairnmind memory inspect ~/src/my-app/.memory/cairnmind
cairnmind memory import ~/src/my-app/.memory/cairnmind --root ~/src/my-app --dry-run
cairnmind memory import ~/src/my-app/.memory/cairnmind --root ~/src/my-app
```

### Excluding files with `.cairnmindignore`

Add a `.cairnmindignore` file (at the root or in subdirectories) using `gitwildmatch` syntax (up to 2 MiB per file, 8,192 characters per line) to combine Cairnmind-specific ignore rules with `.gitignore`, `.git/info/exclude` and nested ignore files (`src/cairnmind/scip/ignore_rules.py`). It applies to file indexing, snapshot export, `cairnmind memory audit` and quote self-healing (`quote_healing_apply`), and is **never** read by `verification.py` (so it never weakens `cairnmind check run` gates). Ignored files are excluded from `ask` indexing, and under the default `team` snapshot profile `memory snapshot` blocks export if an existing record still cites a file matched by `.cairnmindignore` (`snapshot_privacy.py:738-742`). Excluding synthetic fixtures such as `examples/sample-project/` is strictly opt-in, never a hardcoded default. See [WORKFLOW.md](WORKFLOW.md#excluding-files-from-indexing-with-cairnmindignore).

## Reading a snapshot without importing it

To read a snapshot without importing it, use `memory show`. It needs no Java, engine, model or service, and writes nothing. Inside a Cairnmind coding session the running service first confirms that the package belongs to the session's project, as it does for `memory inspect`:

```bash
cairnmind memory show ~/src/my-app/.memory/cairnmind
cairnmind memory show ~/src/my-app/.memory/cairnmind --kind decision --grep login
cairnmind memory show ~/src/my-app/.memory/cairnmind --kind decision --sources
cairnmind memory show ~/src/my-app/.memory/cairnmind --kind plan
```

It validates the package exactly as `memory inspect` does, then prints the snapshot header and the matching records with their status, version, time of last change and source addresses, and plans with their steps and source addresses. `--kind` takes a record kind or `plan`, `--status` a record status, and `--grep` a case-insensitive text. Check runs stored in the snapshot are printed as historical. A task also lists its acceptance criteria, each with the check it is linked to or "no check", and a record that replaced another, or was replaced, names it (`replaces:`, `replaced by:`). `--sources` also prints the text of each record's sources under it, up to 1,200 characters per source and 60,000 in all with a note of what was left out; a source whose text is empty or binary is named and not printed, and a source that supports several records is printed under each. Source text is untrusted, so control characters and terminal escapes are printed as visible escapes. `--grep` also searches the acceptance criteria and check names it prints for tasks, and with `--sources` the source text shown, and only that.

## Evidence states

Each record also has an evidence state, derived whenever it is read and never stored. `anchored` means that at least one supporting source still stands: a file version that is current, or whose identical content is current at the same or, after a move, another path. `evidence_replaced` means that no supporting version stands and at least one supporting file has different content now; when the record carries a quoted passage that occurs in the cited version, Cairnmind also says whether the passage still occurs in the changed file. `orphaned` means that no supporting source has a current version, for example because the only supporting file was deleted. `unverified` means that the record rests on file snapshots imported from another machine and the local files have not been indexed yet. Notes, conversations, plan snapshots and check outputs are statements made once and always stand. The state is as fresh as the last indexing of the project's files. The memory inspector shows it. When a resume packet is prepared, it warns about orphaned and changed records; the warning is advice, so it does not block the resume, and a later change of evidence alone does not invalidate an acknowledged packet. This command lists the records:

```bash
cairnmind memory orphans my-app
```

When a record is anchored to a function, class or method (`metadata.symbol_anchor`), Cairnmind compares the symbol's cross-OS normalised AST body hash rather than the whole file: edits elsewhere in the file or formatting (`ruff format`, `prettier`, comments, CRLF/LF) leave `symbol_state: unchanged` and keep `evidence_state: anchored`. Real body changes report `symbol_changed` (with the commit or timestamp of change) and deletions report `symbol_gone`, without ever mutating `record.status`. Projects may also opt in to at most one repository decision source (`off` by default) via `cairnmind memory decisions my-app [off|comments|adr|trailers]`, creating only `proposed` records idempotently and reporting `tag_removed` instead of deleting records when a tagged comment disappears. For serverless CI drift checks against a Git diff, see [Symbol-anchored evidence, opt-in decisions and `cairnmind scan`](WORKFLOW.md#symbol-anchored-evidence).

## How extraction fares in review

To see how automatic extraction fares in review, run `cairnmind memory extraction-stats my-app` (`--json` for the numbers, the same data as `GET /inspector/extraction-stats?project=...`). For every extractor version stamped on a record (`metadata.extractor`), it counts the extracted records that are still proposed, confirmed, disputed or superseded, and the share confirmed of those reviewed (confirmed or disputed). A record counts as confirmed only when a person confirmed it on this machine; one a memory package brought confirmed is listed apart as confirmed elsewhere and stays out of the share. It reads only record revisions in bounded pages, runs no model, changes nothing and prints numbers, never record text; a project with more than 50,000 extracted records is reported as truncated.

After the extractor changes (`EXTRACTOR_VERSION`), `cairnmind memory reextract my-app [--below-version N] [--dry-run]` extracts again the sources whose extracted records are older. It selects only records the extraction worker wrote and nobody has touched since (still proposed, with the store's extraction mark) whose extractor version is below N (default: this build's; a record with no stamp counts as 0; a larger N is refused), and queues one extract job per source under the key `extract:{source_id}:v{VERSION}`. `--dry-run` prints the counts of records and sources per extractor version and what a real run would queue, and queues nothing; a real run prints the same plus `queued`. Running it again for the same version queues nothing: the job for that source and version already exists (a failed one is retried with `cairnmind jobs retry`). When the new extraction commits, the same transaction supersedes that source's untouched proposals of an older extractor version: one that the new extraction says again (same kind and key or text) is superseded by the new record (`supersedes`), the others are superseded without a replacement; every one stays readable in its revision history. A confirmed, disputed or edited record is never superseded or edited. A failed extraction, or one that writes no record (it proposes nothing, or every record it proposes says what a record already says), changes nothing. Records extracted before 0.11.0 carry no extraction mark and are never selected. An outdated snapshot of a changed file is extracted again like any other source with such proposals, and its new proposals replace the old ones. An acknowledgement stays valid: untouched worker proposals are not part of what an ACK is given for, and only they are superseded. Without models (deterministic-only mode) the real run refuses, as `rebuild-vectors` does, because the jobs loop does not run; `--dry-run` needs no model. A source whose class the chat model server may not receive (`memory_remote_classes`) stays pending as in any extraction. A source the extractor now skips entirely (as the Cairnmind block of `AGENTS.md` since extractor version 2) is handled by the job `reextract` queued, and only by it: that job supersedes the source's untouched proposals of an older extractor version, without a replacement, in one transaction, with the reason "The source is no longer extracted: the current extractor skips it." in each superseded version's `metadata.superseded_reason`; a failure leaves them as they are, and confirmed, disputed and edited records are never touched. An ordinary first extraction of a skipped source supersedes nothing. `--dry-run` lists such sources apart as `skipped_sources` and `skipped_records` (a source with masked secrets is counted as read there; the job decides). With `--below-version N`, the dry run counts only records below N, but the job supersedes every untouched proposal of such a source below the current extractor version. As above, this does not make an open session's acknowledgement stale.

## Possible conflicts

When extraction finds a fact or a decision under a key that is already taken, it stores the new finding beside the old one and marks the pair as a possible conflict. The **Conflicts** view of the memory inspector shows each pending pair with both texts, their evidence times, scope and sources, and says which finding has the newer evidence and whether that order is reliable. You decide: one finding replaces the other and becomes confirmed, both stay because they hold in different scopes, or the alarm is dismissed. A fact and a decision cannot replace each other, so such a pair can only be kept or dismissed. When a marked finding has been replaced in the meantime, the pair is shown against the finding that replaced it. Each decision is saved with an audit note and a new revision, and the scopes you describe are kept on the finding; no source is removed. A model never resolves a pair: the fields that record a decision are ignored when any other writer sends them.

## Proposed findings waiting for review

A proposed finding stays proposed until you confirm or dispute it, and old ones are easy to forget. `cairnmind proposed my-app --days 30` lists the proposed findings that have not been written for 30 days or more, the longest untouched first, each with its id, kind, number of sources and the time of its newest evidence (stated by a source, or only known as "no later than"); `--worktree` narrows it to one worktree and `--json` prints the list. Checkpoints and tasks are left out, as in `brief`. The **Proposed** view of the memory inspector shows the same list for the open project (it reads `GET /inspector/proposed`, which answers what `--json` prints); **Filters** sets the number of days. The list only reads: it changes no record and asks no model. To act on an entry, open it and use **Confirm** or **Dispute**, the inspector's ordinary review with its version check and audit note.

## Import

Import keeps the project's identity and does not replace other projects in the database. Re-importing the same state duplicates nothing; diverging changes require conflict resolution. Search indexes are rebuilt locally. Historical `done` states are preserved, but checks carried over from another machine are not local `fresh` evidence. Logins, client configuration and new sessions are set up locally. See [MEMORY_CONTRACTS.md](MEMORY_CONTRACTS.md) for the format contract, limits and restore rules.

## External review and buyer/builder interoperability

Portable snapshots let one team or contractor (the *builder*) hand over project memory — including historical check runs — to an independent reviewer or recipient (the *buyer*) who runs the repository's checks locally or in CI.

### Threat model

An exported snapshot is **historical evidence, not a signed third-party attestation**. Cairnmind does not provide cryptographic signing, Sigstore/Rekor transparency logs, SLSA provenance or TEE attestations. Any `check_run` inside a snapshot is an untrusted claim that the builder recorded on their machine:

- Importing a snapshot always labels its check runs `origin: portable_import` (reported-only; never `fresh`, never unlocking `done`).
- Reading a snapshot directly without importing treats its check runs as `portable_snapshot` with `claimed_origin` and `verified_locally: false` — never as local runs, even though the snapshot JSON stores the builder's raw `origin: "local_runner"`.
- Cairnmind never auto-executes commands or check profiles from an imported snapshot. The reviewer independently runs the repository's tracked `.cairnmind/checks.toml` (see [Named check profiles](WORKFLOW.md#named-check-profiles)) and then runs the read-only `cairnmind check compare` command. Comparing runs never upgrades `portable_import` to `local_runner` and never marks a task `done`.

### Two-operator workflow

1. **Builder exports a snapshot** (default `--profile team` omits raw transcripts and stores code quotes by reference):

   ```bash
   cairnmind memory snapshot my-app --profile team
   ```

2. **Reviewer validates and inspects the snapshot offline** (no engine, service or import required; default `memory show` output is unchanged):

   ```bash
   cairnmind memory inspect ~/handoff/.memory/cairnmind
   cairnmind memory audit ~/handoff/.memory/cairnmind --no-history
   cairnmind memory show ~/handoff/.memory/cairnmind --checks
   cairnmind memory show ~/handoff/.memory/cairnmind --kind check_run
   cairnmind memory show ~/handoff/.memory/cairnmind --kind check_run --sources
   cairnmind memory show ~/handoff/.memory/cairnmind --kind check_run --json
   ```

   `--checks` appends each run's verification fields (`origin` labelled `claimed by snapshot; not verified locally`, `head`, `manifest_hash`, `profile_hash`, `task_definition_hash`, `fingerprint`, `returncode`, `outcome`, `passed`, `reasons`, `worktree` and `stdout`/`stderr` SHA-256 hashes). `--kind check_run` omits `Records` and `Plans` to list only historical check runs (rejecting `--status`, since check runs have no status). Adding `--sources` prints bounded, escaped `stdout`/`stderr` text within the shared 60,000-character limit.

3. **Reviewer either compares directly against the snapshot (`--snapshot`) or imports it first:**

   ```bash
   # Optional: import into a local project (demotes check runs to origin=portable_import)
   cairnmind memory import ~/handoff/.memory/cairnmind --root ~/src/my-app --dry-run
   cairnmind memory import ~/handoff/.memory/cairnmind --root ~/src/my-app

   # Inspect local vs. imported runs bound to a worktree
   cairnmind check list my-app --worktree ~/src/my-app --origin all
   ```

   (`--origin` accepts `all`, `local_runner` or `portable_import`, and `--worktree` respects `memory_bindings` for imported runs.)

4. **Reviewer runs the tracked check profile locally** on their own checkout (or in CI) and **compares**:

   ```bash
   cairnmind check run my-app unit --task TASK_ID

   # Compare imported portable_import runs against local_runner runs
   cairnmind check compare my-app --profile unit --json
   cairnmind check compare my-app --profile unit --strict

   # Or compare directly against an unimported snapshot directory
   cairnmind check compare my-app --snapshot ~/handoff/.memory/cairnmind --profile unit --strict
   ```

   Additional filters: `--task TASK_ID`, `--worktree PATH`, `--exported-run RUN_ID`, `--local-run RUN_ID` and `--limit N` (default `50`, range `1`–`200`). `check compare` is strictly read-only, writes nothing and runs without starting the service.

### What is compared

| Category | Fields | Role |
| --- | --- | --- |
| **Core (decide verdict)** | `head`, `manifest_hash`, `profile_hash`, `returncode` | All four must be valid, stable and equal (`match: true`) for `reproduced`. `head` and `manifest_hash` require `status == "fresh"` and identical `code_before`/`code_after` values (and matching `fingerprint`). `profile_hash` must be a non-empty string. `returncode` must be a strict integer (booleans such as `false`/`true` are rejected). |
| **Secondary (informational)** | `output_sha256` (`stdout`/`stderr`), `task_definition_hash`, `fingerprint`, `profile_id`, `task_id`, `outcome`, `passed`, `started_at`, `ended_at`, `worktree`, `claimed_origin`, `portable_provenance`, `snapshot_id` | Shown for context only; they never flip a verdict between `reproduced` and `mismatch`. Raw `stdout`/`stderr` text is never included in comparison output. |

### Verdicts and exit codes

Each compared pair receives one verdict:

- **`reproduced`**: both sides are valid, stable and `fresh` with distinct provenance (foreign vs. `local_runner`), and all four core fields match. Always check `both_passed` (and `summary.reproduced_both_passed`): it is `true` only when both sides have `passed: true`, `outcome: "completed"` and integer `returncode: 0`. Reproducing a failing run (`returncode: 1`) gives `reproduced` with `both_passed: false` — never a passing check.
- **`mismatch`**: both sides are valid and stable, and at least one core field differs (`mismatched_fields` plus a `diagnostic` explaining likely causes: `head`-only means a different commit over an identical tree; `manifest_hash` with matching `head` means uncommitted edits, CRLF differences, untracked files or `extra_inputs`; `profile_hash` means a changed check definition; `returncode`-only means an environment difference, flakiness or an irreproducible/untrusted claim).
- **`unknown`**: either side has a missing or malformed required field (including a boolean `returncode`), `status != "fresh"`, or mid-run drift (`code_before` vs. `code_after`).
- **`missing_local`**: no matching `local_runner` candidate exists (`local: null`, `both_passed: false`).

Automatic pairing selects the most recent matching `local_runner` run by freshness, identity and timestamp — never by `returncode` — so a newer failing rerun on the same tree and profile is never hidden behind an older passing run. Pass `--local-run RUN_ID` to inspect a specific run explicitly.

| Exit code | Meaning |
| --- | --- |
| `0` | Default mode; with `--strict`, `summary.mismatch == 0`, `summary.missing_local == 0` and `summary.unknown == 0` (still verify `reproduced_both_passed` / `compared` when gating on passing tests) |
| `1` | With `--strict`, at least one pair is `mismatch`, `missing_local` or `unknown` |
| `2` | Invalid arguments or `--limit`, missing/tampered/unauthorized snapshot, unknown run ID, wrong run origin (for example comparing two `portable_import` runs or passing a `local_runner` as `--exported-run`), or an explicit run outside `--worktree` |

See [Check-run provenance and bounded comparison](MEMORY_CONTRACTS.md#check-run-provenance-and-bounded-comparison) for the full `schema_version: 1` contract.

### Note on `examples/sample-project`

The committed sample snapshot in `examples/sample-project/.memory/cairnmind/` is generated on Linux/WSL2 by `scripts/build_sample_memory.py` inside a temporary neutral Git repository at `/tmp/cairnmind-sample/trail-notes` with `profile="team"`, LF (`\n`) line endings (`core.autocrlf false`), and `.memory/`, `__pycache__/` and `README.md` excluded from the copied tree. Its recorded `head` is that synthetic build-time commit (not this repository's `HEAD`). When you compare it with a local rerun inside your own repository checkout, expect `profile_hash` and `returncode` to match while `head` (and `manifest_hash` if `README.md` or CRLF line endings differ) reports `mismatch`.

## Self-healing quote references

When importing a portable snapshot into a Git repository whose files have moved or been refactored since the snapshot was taken (or when running `cairnmind memory heal PROJECT`), Cairnmind scans Git diffs and uses tree-sitter AST scope/token analysis plus surrounding context matching to relocate moved quoted blocks automatically:

- **SHA-256 content immutability:** a relocated quote is healed only when the SHA-256 checksum of the new location matches the original quote verbatim. Changing even a single character invalidates the reference (`stale_ref`).
- **Partial modification guard:** if only a fragment of a quoted line was modified, Cairnmind never guesses the text; it rejects automatic repair and marks the evidence `validation_failed` (with `ref_status: stale_ref`), requiring human intervention.
- **When a quote moves by itself:** only when the move is unambiguous: the same text byte for byte, one copy at the place the diff maps to or one copy in the same enclosing symbol (several copies only when exactly one of them is in that symbol). For a quote outside any function or class (Markdown, plain text, configuration, top-level code) the line directly above or directly below the old quote must also still be directly above or below the new copy, byte for byte; an empty or blank neighbour is no evidence, and a common line elsewhere in the file does not count. Anything else ends `stale_ref`, `ambiguous_context` or `validation_failed`, and a person decides, also for a record a person confirmed.
- **Ambiguity guard:** if multiple identical code blocks exist without unique surrounding or AST context, Cairnmind refuses to guess and reports `ambiguous_context`.
- **Optimistic concurrency (CAS) and audit log:** every reference update rewrites `metadata.quote_ref` (new `commit_sha`, `line_start`, `line_end`, `path`), bumps the record version under CAS (`expected_version`), and records an immutable `heal://` audit entry readable via `cairnmind memory heal-audit PROJECT`.

```bash
cairnmind memory heal my-app --dry-run
cairnmind memory heal my-app
cairnmind memory heal-audit my-app
```

## Team memory

A snapshot carries one person's whole memory. To share what a team agreed on, publish it: only records a person confirmed (decisions, constraints, facts and tasks, and plans) are written, one readable file per record, to `.memory/cairnmind-published/` in the repository, and they go through review like code.

1. Confirm the records in the memory inspector (`Ctrl+B i`); a proposed record is never published.
2. `cairnmind memory publish my-app --preview` shows what would be written and what is held back, and why; `cairnmind memory publish my-app` writes it. Every publication first passes a secrets scan.
3. Commit the directory with `git add .memory/cairnmind-published && git commit` and open a pull request; Cairnmind never stages, commits or pushes. `cairnmind memory diff BASE HEAD` (or the `.github/workflows/memory.yml` workflow) shows the change for review, and `cairnmind memory check-published DIR` checks a directory in CI without a store or model.
4. After the merge, each teammate imports it: `cairnmind memory import-published ~/src/my-app/.memory/cairnmind-published --project my-app`, or `cairnmind memory import-commit main --project my-app`, which also checks every quoted passage against that commit's code. Add `--dry-run` first to see what it would change. Nothing imported is shown as verified or as confirmed by you. When the import would replace a record you confirmed or disputed on this computer, the command line refuses it and lists those records. Run it from the memory view of the workspace instead: **Team memory** asks for the published folder or a commit, checks it, shows every record of yours it would replace and every record it takes from the published side, and imports only after you agree. To take the published side of a record that diverged, paste the file names the check lists into its last field (from a folder; a commit cannot take a diverged record).

Another clone or worktree of the same repository is a folder of the same project: register it with `cairnmind project root my-app ~/src/my-app-other` before publishing or importing there. The format, the trust rules, the secrets scan and the CI workflow are in [MEMORY_CONTRACTS.md](MEMORY_CONTRACTS.md#published-memory-version-1).
