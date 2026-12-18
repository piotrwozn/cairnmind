"""Read-only, deterministic bounded comparison of exported vs local check runs.

Compares historical ``check_runs`` imported from a portable snapshot (``origin == "portable_import"``)
or loaded directly from a validated portable snapshot directory (classified as
``source_kind: "portable_snapshot"``) against independent local reruns
(``origin == "local_runner"``) on four core fields: ``head``, ``manifest_hash``,
``profile_hash``, and ``returncode``.

This module never mutates the store, never upgrades imported runs to local authority,
never executes commands or imported profiles, and never returns raw ``stdout``/``stderr`` text.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any

from cairnmind.memory.memory import _load_snapshot
from cairnmind.memory.memory_paths import memory_bindings, origin_relative_parts
from cairnmind.memory.verification import _root
from cairnmind.pal.path_spelling import same_path
from cairnmind.pal.terminal_safe import safe_text
from cairnmind.storage.sql import clean_row
from cairnmind.storage.storage_query import asc, db_find, desc, eq, is_in

SCHEMA_VERSION = 1
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
SOURCE_BATCH_SIZE = 500
CORE_FIELDS = ("head", "manifest_hash", "profile_hash", "returncode")
ATTESTATION_NOTE = (
    "Bounded comparison checks independent local reproduction of exported evidence; "
    "exported snapshots are historical claims, not cryptographic or TEE attestations."
)


@dataclass(frozen=True)
class _ParsedRun:
    head: str | None
    head_error: str | None
    manifest_hash: str | None
    manifest_error: str | None
    fingerprint: str | None
    profile_hash: str | None
    profile_error: str | None
    returncode: int | None
    returncode_error: str | None

    @property
    def is_fresh_stable(self) -> bool:
        return (
            self.head is not None
            and self.manifest_hash is not None
            and self.fingerprint is not None
        )


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _run_passed(run: Mapping[str, Any]) -> bool:
    code = run.get("returncode")
    return (
        run.get("passed") is True
        and run.get("outcome") == "completed"
        and type(code) is int
        and code == 0
    )


def _status_label(value: object) -> str:
    if isinstance(value, str) and value:
        return safe_text(value, limit=32)
    return "missing" if value is None else type(value).__name__


def _parse_code_fields(
    run: Mapping[str, Any],
) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    before = run.get("code_before")
    after = run.get("code_after")
    if not isinstance(before, Mapping) or not isinstance(after, Mapping):
        err = "missing code_before/code_after state"
        return None, err, None, err, None
    b_status = before.get("status")
    a_status = after.get("status")
    if b_status != "fresh" or a_status != "fresh":
        err = f"code state is not fresh (before={_status_label(b_status)}, after={_status_label(a_status)})"
        return None, err, None, err, None
    fp_before = before.get("fingerprint")
    fp_after = after.get("fingerprint")
    if not _nonempty_str(fp_before) or not _nonempty_str(fp_after):
        err = "missing code fingerprint"
        return None, err, None, err, None
    if fp_before != fp_after:
        err = "mid-run drift: fingerprint changed during check"
        return None, err, None, err, None

    def _stable_key(key: str) -> tuple[str | None, str | None]:
        val_before = before.get(key)
        val_after = after.get(key)
        if not isinstance(val_before, str) or not val_before or not isinstance(val_after, str) or not val_after:
            return None, f"missing {key}"
        if val_before != val_after:
            return None, f"mid-run drift: {key} changed during check"
        return val_before, None

    head, head_err = _stable_key("head")
    manifest, manifest_err = _stable_key("manifest_hash")
    return head, head_err, manifest, manifest_err, str(fp_before)


def _parse_run(run: Mapping[str, Any]) -> _ParsedRun:
    head, head_err, manifest, manifest_err, fingerprint = _parse_code_fields(run)
    raw_profile = run.get("profile_hash")
    if isinstance(raw_profile, str) and raw_profile:
        profile_hash: str | None = raw_profile
        profile_err: str | None = None
    else:
        profile_hash = None
        profile_err = "missing or invalid profile_hash"
    raw_code = run.get("returncode")
    if type(raw_code) is int:
        returncode: int | None = raw_code
        code_err: str | None = None
    elif isinstance(raw_code, bool):
        returncode = None
        code_err = "invalid returncode (boolean is not accepted)"
    else:
        returncode = None
        code_err = "missing or invalid returncode"
    return _ParsedRun(
        head=head,
        head_error=head_err,
        manifest_hash=manifest,
        manifest_error=manifest_err,
        fingerprint=fingerprint,
        profile_hash=profile_hash,
        profile_error=profile_err,
        returncode=returncode,
        returncode_error=code_err,
    )


def run_matches_worktree(
    run: Mapping[str, Any],
    scope: Path | str | None,
    bindings: Iterable[tuple[PurePath | str, Path | str]],
) -> bool:
    """Whether ``run`` falls under local worktree ``scope`` honoring ``memory_bindings`` precedence.

    For ``portable_import`` runs, an explicit binding matching ``origin_root`` takes strict precedence:
    if bound, ``scope`` must match the bound local root and we never fall back to raw ``run["worktree"]``
    (preventing a foreign run whose origin path collides with a different local root from leaking into it).
    """
    if scope is None:
        return True
    wt = run.get("worktree")
    if run.get("origin") != "portable_import":
        return isinstance(wt, str) and bool(wt) and same_path(wt, scope)

    provenance = run.get("portable_provenance")
    prov_origin = provenance.get("origin_root") if isinstance(provenance, Mapping) else None
    origin_root = prov_origin if isinstance(prov_origin, str) and prov_origin else wt
    if isinstance(origin_root, str) and origin_root:
        matched_locals = [
            local for bound_origin, local in bindings
            if origin_relative_parts(origin_root, bound_origin) == ()
        ]
        if matched_locals:
            return any(same_path(local, scope) for local in matched_locals)

    if not isinstance(wt, str) or not wt or "\x00" in wt:
        return False
    return Path(wt).is_absolute() and same_path(wt, scope)


def _source_digest(row: Mapping[str, Any]) -> str | None:
    metadata = row.get("metadata")
    if isinstance(metadata, Mapping):
        raw_sha = metadata.get("raw_sha256")
        if isinstance(raw_sha, str) and raw_sha:
            return raw_sha
    sha = row.get("sha256")
    return sha if isinstance(sha, str) and sha else None


def _load_store_source_digests(
    store: Any,
    project_id: str,
    source_ids: Sequence[str],
    *,
    batch_size: int = SOURCE_BATCH_SIZE,
) -> dict[str, str]:
    unique = sorted({sid for sid in source_ids if _nonempty_str(sid)})
    digests: dict[str, str] = {}
    for start in range(0, len(unique), batch_size):
        chunk = unique[start : start + batch_size]
        rows = db_find(
            store,
            "sources",
            [eq("project_id", project_id), is_in("id", chunk)],
            columns=("id", "sha256", "metadata"),
        )
        for row in rows:
            sid = row.get("id")
            digest = _source_digest(row)
            if isinstance(sid, str) and sid and digest is not None:
                digests[sid] = digest
    return digests


def _collect_stream_source_ids(runs: Iterable[Mapping[str, Any]]) -> list[str]:
    collected: list[str] = []
    for run in runs:
        source_ids = run.get("source_ids")
        if not isinstance(source_ids, Mapping):
            continue
        for stream in ("stdout", "stderr"):
            sid = source_ids.get(stream)
            if isinstance(sid, str) and sid:
                collected.append(sid)
    return collected


def _output_sha256(run: Mapping[str, Any], digests: Mapping[str, str]) -> dict[str, str | None]:
    source_ids = run.get("source_ids")
    if not isinstance(source_ids, Mapping):
        return {"stdout": None, "stderr": None}
    out: dict[str, str | None] = {}
    for stream in ("stdout", "stderr"):
        sid = source_ids.get(stream)
        out[stream] = digests.get(sid) if isinstance(sid, str) and sid else None
    return out


def _claimed_origin(run: Mapping[str, Any], source_kind: str) -> str:
    if source_kind == "portable_snapshot":
        raw = run.get("origin")
        return raw if isinstance(raw, str) and raw else "unknown"
    provenance = run.get("portable_provenance")
    if isinstance(provenance, Mapping):
        original = provenance.get("original_origin")
        if isinstance(original, str) and original:
            return original
    return "unknown"


def _summarize_exported(
    run: Mapping[str, Any],
    parsed: _ParsedRun,
    *,
    source_kind: str,
    snapshot_id: str | None,
    digests: Mapping[str, str],
) -> dict[str, Any]:
    provenance = run.get("portable_provenance")
    clean_prov = dict(provenance) if (source_kind == "portable_import" and isinstance(provenance, Mapping)) else None
    return {
        "run_id": _opt_str(run.get("id")),
        "source_kind": source_kind,
        "claimed_origin": _claimed_origin(run, source_kind),
        "profile_id": _opt_str(run.get("profile_id")),
        "task_id": _opt_str(run.get("task_id")),
        "task_definition_hash": _opt_str(run.get("task_definition_hash")),
        "fingerprint": parsed.fingerprint,
        "outcome": _opt_str(run.get("outcome")),
        "passed": run.get("passed") is True,
        "started_at": _opt_str(run.get("started_at")),
        "ended_at": _opt_str(run.get("ended_at")),
        "worktree": _opt_str(run.get("worktree")),
        "portable_provenance": clean_prov,
        "snapshot_id": snapshot_id,
        "output_sha256": _output_sha256(run, digests),
    }


def _summarize_local(
    run: Mapping[str, Any],
    parsed: _ParsedRun,
    *,
    digests: Mapping[str, str],
) -> dict[str, Any]:
    return {
        "run_id": _opt_str(run.get("id")),
        "source_kind": "local_runner",
        "origin": "local_runner",
        "profile_id": _opt_str(run.get("profile_id")),
        "task_id": _opt_str(run.get("task_id")),
        "task_definition_hash": _opt_str(run.get("task_definition_hash")),
        "fingerprint": parsed.fingerprint,
        "outcome": _opt_str(run.get("outcome")),
        "passed": run.get("passed") is True,
        "started_at": _opt_str(run.get("started_at")),
        "ended_at": _opt_str(run.get("ended_at")),
        "worktree": _opt_str(run.get("worktree")),
        "portable_provenance": None,
        "snapshot_id": None,
        "output_sha256": _output_sha256(run, digests),
    }


def _field_entry(
    exp_val: str | int | None,
    exp_err: str | None,
    loc_present: bool,
    loc_val: str | int | None,
    loc_err: str | None,
) -> dict[str, Any]:
    if not loc_present:
        reason = "no matching local run" if exp_err is None else f"no matching local run; exported: {exp_err}"
        return {"exported": exp_val, "local": None, "match": None, "reason": reason}
    if exp_err is not None and loc_err is not None:
        return {"exported": exp_val, "local": loc_val, "match": None, "reason": f"exported: {exp_err}; local: {loc_err}"}
    if exp_err is not None:
        return {"exported": exp_val, "local": loc_val, "match": None, "reason": f"exported: {exp_err}"}
    if loc_err is not None:
        return {"exported": exp_val, "local": loc_val, "match": None, "reason": f"local: {loc_err}"}
    if exp_val == loc_val:
        return {"exported": exp_val, "local": loc_val, "match": True, "reason": "match"}
    return {"exported": exp_val, "local": loc_val, "match": False, "reason": "mismatch"}


def _mismatch_diagnostic(mismatched: list[str]) -> str:
    if mismatched == ["head"]:
        return (
            "head differs while manifest_hash, profile_hash, and returncode match "
            "(likely a different Git commit object or timestamp over an identical tree)."
        )
    if mismatched == ["manifest_hash"]:
        return (
            "manifest_hash differs with matching head "
            "(check uncommitted edits, CRLF line endings, untracked files, or extra_inputs)."
        )
    if mismatched == ["profile_hash"]:
        return "profile_hash differs (different check argv, cwd, limits, or extra_inputs)."
    if mismatched == ["returncode"]:
        return (
            "returncode differs on matching head, manifest_hash, and profile_hash "
            "(possible environment difference, flakiness, or irreproducible/untrusted builder report)."
        )
    parts: list[str] = []
    if "head" in mismatched:
        parts.append("different Git commit head")
    if "manifest_hash" in mismatched:
        parts.append("different working-tree/extra_inputs manifest_hash")
    if "profile_hash" in mismatched:
        parts.append("different check profile_hash (argv/cwd/limits/extra_inputs)")
    if "returncode" in mismatched:
        parts.append("different returncode")
    return f"Multiple core fields differ ({', '.join(mismatched)}): {'; '.join(parts)}."


def _compare_pair(
    exp_run: Mapping[str, Any],
    exp_parsed: _ParsedRun,
    loc_run: Mapping[str, Any] | None,
    loc_parsed: _ParsedRun | None,
    *,
    source_kind: str,
    snapshot_id: str | None,
    exported_digests: Mapping[str, str],
    local_digests: Mapping[str, str],
) -> dict[str, Any]:
    loc_present = loc_run is not None and loc_parsed is not None
    fields = {
        "head": _field_entry(
            exp_parsed.head,
            exp_parsed.head_error,
            loc_present,
            loc_parsed.head if loc_parsed else None,
            loc_parsed.head_error if loc_parsed else None,
        ),
        "manifest_hash": _field_entry(
            exp_parsed.manifest_hash,
            exp_parsed.manifest_error,
            loc_present,
            loc_parsed.manifest_hash if loc_parsed else None,
            loc_parsed.manifest_error if loc_parsed else None,
        ),
        "profile_hash": _field_entry(
            exp_parsed.profile_hash,
            exp_parsed.profile_error,
            loc_present,
            loc_parsed.profile_hash if loc_parsed else None,
            loc_parsed.profile_error if loc_parsed else None,
        ),
        "returncode": _field_entry(
            exp_parsed.returncode,
            exp_parsed.returncode_error,
            loc_present,
            loc_parsed.returncode if loc_parsed else None,
            loc_parsed.returncode_error if loc_parsed else None,
        ),
    }

    exp_summary = _summarize_exported(
        exp_run,
        exp_parsed,
        source_kind=source_kind,
        snapshot_id=snapshot_id,
        digests=exported_digests,
    )
    if loc_run is None or loc_parsed is None:
        return {
            "profile_id": exp_summary["profile_id"],
            "verdict": "missing_local",
            "both_passed": False,
            "mismatched_fields": [],
            "diagnostic": "No matching local_runner check run found.",
            "exported": exp_summary,
            "local": None,
            "fields": fields,
        }

    loc_summary = _summarize_local(loc_run, loc_parsed, digests=local_digests)
    unknown_fields = [name for name in CORE_FIELDS if fields[name]["match"] is None]
    mismatched_fields = sorted(name for name in CORE_FIELDS if fields[name]["match"] is False)
    if unknown_fields:
        verdict = "unknown"
        details = "; ".join(f"{name}: {fields[name]['reason']}" for name in unknown_fields)
        diagnostic: str | None = f"Cannot compare cleanly ({details})."
        both_passed = False
    elif mismatched_fields:
        verdict = "mismatch"
        diagnostic = _mismatch_diagnostic(mismatched_fields)
        both_passed = False
    else:
        verdict = "reproduced"
        diagnostic = None
        both_passed = _run_passed(exp_run) and _run_passed(loc_run)

    return {
        "profile_id": exp_summary["profile_id"],
        "verdict": verdict,
        "both_passed": both_passed,
        "mismatched_fields": mismatched_fields,
        "diagnostic": diagnostic,
        "exported": exp_summary,
        "local": loc_summary,
        "fields": fields,
    }


def _sort_runs_newest(runs: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(runs, key=lambda row: str(row.get("id") or ""))
    ordered.sort(key=lambda row: str(row.get("ended_at") or ""), reverse=True)
    return ordered


def _select_best_local(
    exp_run: Mapping[str, Any],
    exp_parsed: _ParsedRun,
    candidates: Sequence[tuple[dict[str, Any], _ParsedRun]],
    *,
    same_project: bool,
) -> tuple[dict[str, Any], _ParsedRun] | None:
    """Pick the single deterministic local candidate without scoring on ``returncode``.

    Omitting ``returncode`` and ``all_4_match`` preserves the invariant that a newer failing
    rerun on an identical ``(head, manifest_hash, profile_hash)`` is never hidden behind an
    older passing run. Ties on equal scores and timestamps break to ascending ``id``.
    """
    exp_profile = _opt_str(exp_run.get("profile_id"))
    if exp_profile is None:
        return None
    matching = [pair for pair in candidates if pair[0].get("profile_id") == exp_profile]
    if not matching:
        return None
    matching.sort(key=lambda pair: str(pair[0].get("id") or ""))
    exp_task = _opt_str(exp_run.get("task_id"))
    exp_tdh = _opt_str(exp_run.get("task_definition_hash"))

    def _score(pair: tuple[dict[str, Any], _ParsedRun]) -> tuple[int, int, int, int, str]:
        loc_run, loc_parsed = pair
        loc_task = _opt_str(loc_run.get("task_id"))
        loc_tdh = _opt_str(loc_run.get("task_definition_hash"))
        head_match = exp_parsed.head is not None and loc_parsed.head == exp_parsed.head
        manifest_match = (
            exp_parsed.manifest_hash is not None
            and loc_parsed.manifest_hash == exp_parsed.manifest_hash
        )
        profile_match = (
            exp_parsed.profile_hash is not None
            and loc_parsed.profile_hash == exp_parsed.profile_hash
        )
        return (
            int(loc_parsed.is_fresh_stable),
            int(same_project and exp_task is not None and exp_task == loc_task),
            int(exp_tdh is not None and exp_tdh == loc_tdh),
            int(head_match) + int(manifest_match) + int(profile_match),
            str(loc_run.get("ended_at") or ""),
        )

    return max(matching, key=_score)


def _find_run_by_id(runs: Sequence[dict[str, Any]], run_id: str) -> dict[str, Any] | None:
    return next((row for row in runs if row.get("id") == run_id), None)


def compare_checks(
    store: Any,
    project_id: Path | str,
    *,
    worktree: Path | str | None = None,
    task_id: str | None = None,
    profile_id: str | None = None,
    snapshot: Path | str | None = None,
    exported_run_id: str | None = None,
    local_run_id: str | None = None,
    limit: int = DEFAULT_LIMIT,
    expected_snapshot_id: str | None = None,
    expected_snapshot_project_id: str | None = None,
) -> dict[str, Any]:
    """Compare exported (``portable_import`` or ``snapshot``) check runs against local runs."""
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be an integer between 1 and {MAX_LIMIT}")

    project = store.resolve_project(project_id)
    if project is None:
        raise ValueError(f"Unknown project: {project_id}")
    pid = str(project["id"])
    project_name = str(project.get("name") or "")
    scope = str(_root(store, pid, worktree)) if worktree is not None else None
    bindings = memory_bindings(store, pid) if (scope is not None and snapshot is None) else []

    store_runs = [
        clean_row(row)
        for row in db_find(
            store,
            "check_runs",
            [eq("project_id", pid)],
            order_by=(desc("ended_at"), asc("id")),
        )
    ]

    snapshot_info: dict[str, Any] | None = None
    snapshot_id: str | None = None
    snapshot_digests: dict[str, str] | None = None
    if snapshot is not None:
        mode = "snapshot"
        source_kind = "portable_snapshot"
        _, _, manifest, payload = _load_snapshot(snapshot)
        if expected_snapshot_id is not None and manifest["snapshot_id"] != expected_snapshot_id:
            raise ValueError("Memory package changed while it was being authorized")
        snap_project = _as_mapping(manifest.get("project"))
        if expected_snapshot_project_id is not None and snap_project.get("id") != expected_snapshot_project_id:
            raise ValueError("Snapshot does not belong to this project")
        snapshot_id = str(manifest["snapshot_id"])
        same_project = snap_project.get("id") == pid
        snapshot_info = {
            "snapshot_id": snapshot_id,
            "project": {
                "id": _opt_str(snap_project.get("id")),
                "name": _opt_str(snap_project.get("name")),
            },
            "origin_root": _opt_str(manifest.get("origin_root")),
            "created_at": _opt_str(manifest.get("created_at")),
            "profile": _opt_str(manifest.get("profile")),
        }
        snapshot_runs = [
            clean_row(row) for row in (payload.get("check_runs") or []) if isinstance(row, Mapping)
        ]
        snapshot_digests = {}
        for src in payload.get("sources") or ():
            if not isinstance(src, Mapping):
                continue
            sid = src.get("id")
            digest = _source_digest(src)
            if isinstance(sid, str) and sid and digest is not None:
                snapshot_digests[sid] = digest

        if exported_run_id is not None:
            found_exp = _find_run_by_id(snapshot_runs, exported_run_id)
            if found_exp is None:
                raise ValueError("Exported check run not found in snapshot")
            exported_candidates = [found_exp]
        else:
            exported_candidates = snapshot_runs
            if task_id is not None and (
                same_project or any(row.get("task_id") == task_id for row in exported_candidates)
            ):
                exported_candidates = [row for row in exported_candidates if row.get("task_id") == task_id]
            if profile_id is not None:
                exported_candidates = [
                    row for row in exported_candidates if row.get("profile_id") == profile_id
                ]
    else:
        if expected_snapshot_id is not None or expected_snapshot_project_id is not None:
            raise ValueError("Snapshot authorization pins require snapshot mode")
        mode = "imported"
        source_kind = "portable_import"
        same_project = True
        if exported_run_id is not None:
            found_exp = _find_run_by_id(store_runs, exported_run_id)
            if found_exp is None:
                raise ValueError("Exported check run not found in project")
            if found_exp.get("origin") != "portable_import":
                raise ValueError(
                    "Exported run must have origin 'portable_import' "
                    "(refusing to compare non-imported run as exported)"
                )
            if not run_matches_worktree(found_exp, scope, bindings):
                raise ValueError("Exported check run is outside the selected worktree scope")
            exported_candidates = [found_exp]
        else:
            exported_candidates = [
                row for row in store_runs
                if row.get("origin") == "portable_import" and run_matches_worktree(row, scope, bindings)
            ]
            if task_id is not None:
                exported_candidates = [row for row in exported_candidates if row.get("task_id") == task_id]
            if profile_id is not None:
                exported_candidates = [
                    row for row in exported_candidates if row.get("profile_id") == profile_id
                ]

    ordered_exported = _sort_runs_newest(exported_candidates)
    total_exported = len(ordered_exported)
    selected_exported = ordered_exported[:limit]
    truncated = total_exported > limit

    pinned_local: tuple[dict[str, Any], _ParsedRun] | None = None
    if local_run_id is not None:
        found_loc = _find_run_by_id(store_runs, local_run_id)
        if found_loc is None:
            raise ValueError("Local check run not found in project")
        if found_loc.get("origin") != "local_runner":
            raise ValueError(
                "Local run must have origin 'local_runner' "
                "(cannot use 'portable_import' as local verification)"
            )
        if not run_matches_worktree(found_loc, scope, bindings):
            raise ValueError("Local check run is outside the selected worktree scope")
        pinned_local = (found_loc, _parse_run(found_loc))
        local_pool = [pinned_local]
    else:
        filtered_local = [
            row for row in store_runs
            if row.get("origin") == "local_runner" and run_matches_worktree(row, scope, bindings)
        ]
        if task_id is not None:
            filtered_local = [row for row in filtered_local if row.get("task_id") == task_id]
        if profile_id is not None:
            filtered_local = [row for row in filtered_local if row.get("profile_id") == profile_id]
        local_pool = [(row, _parse_run(row)) for row in filtered_local]

    parsed_exported = [(row, _parse_run(row)) for row in selected_exported]
    pairings: list[tuple[dict[str, Any], _ParsedRun, dict[str, Any] | None, _ParsedRun | None]] = []
    matched_local_objs: set[int] = set()
    for exp_run, exp_parsed in parsed_exported:
        chosen = (
            pinned_local
            if pinned_local is not None
            else _select_best_local(exp_run, exp_parsed, local_pool, same_project=same_project)
        )
        if chosen is not None:
            matched_local_objs.add(id(chosen[0]))
            pairings.append((exp_run, exp_parsed, chosen[0], chosen[1]))
        else:
            pairings.append((exp_run, exp_parsed, None, None))

    store_source_runs: list[Mapping[str, Any]] = [
        loc_run for loc_run, _ in local_pool if id(loc_run) in matched_local_objs
    ]
    if snapshot_digests is None:
        store_source_runs.extend(selected_exported)
    store_digests = _load_store_source_digests(store, pid, _collect_stream_source_ids(store_source_runs))
    exported_digests = snapshot_digests if snapshot_digests is not None else store_digests

    comparisons: list[dict[str, Any]] = []
    counts = {"reproduced": 0, "reproduced_both_passed": 0, "mismatch": 0, "unknown": 0, "missing_local": 0}
    for exp_run, exp_parsed, loc_run, loc_parsed in pairings:
        entry = _compare_pair(
            exp_run,
            exp_parsed,
            loc_run,
            loc_parsed,
            source_kind=source_kind,
            snapshot_id=snapshot_id,
            exported_digests=exported_digests,
            local_digests=store_digests,
        )
        comparisons.append(entry)
        verdict = entry["verdict"]
        counts[verdict] += 1
        if verdict == "reproduced" and entry["both_passed"]:
            counts["reproduced_both_passed"] += 1

    unmatched_local = sum(1 for loc_run, _ in local_pool if id(loc_run) not in matched_local_objs)
    return {
        "schema_version": SCHEMA_VERSION,
        "project": {"id": pid, "name": project_name},
        "worktree": scope,
        "mode": mode,
        "snapshot": snapshot_info,
        "attestation_note": ATTESTATION_NOTE,
        "limit": limit,
        "total_exported": total_exported,
        "truncated": truncated,
        "summary": {
            "compared": len(comparisons),
            **counts,
            "unmatched_local": unmatched_local,
        },
        "comparisons": comparisons,
    }


def _line(value: object) -> str:
    text = safe_text(str(value).replace("\r\n", "\n"))
    text = text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    return " ".join(text.split())


def _fmt_opt(value: object) -> str:
    return "null" if value is None else _line(value)


def _verdict_label(item: Mapping[str, Any]) -> str:
    verdict = str(item.get("verdict") or "unknown")
    if verdict == "reproduced":
        if item.get("both_passed") is True:
            return "REPRODUCED (both passed)"
        fields = item.get("fields")
        rc_entry = fields.get("returncode") if isinstance(fields, Mapping) else None
        rc = rc_entry.get("local") if isinstance(rc_entry, Mapping) else None
        return f"REPRODUCED (both failed, rc={_fmt_opt(rc)})"
    if verdict == "mismatch":
        return "MISMATCH"
    if verdict == "missing_local":
        return "MISSING_LOCAL"
    return "UNKNOWN"


def render_check_comparison(report: Mapping[str, Any]) -> str:
    """Render a bounded comparison report as concise, terminal-safe plain text."""
    project = _as_mapping(report.get("project"))
    summary = _as_mapping(report.get("summary"))
    comparisons = report.get("comparisons")
    items = list(comparisons) if isinstance(comparisons, (list, tuple)) else []
    mode = _line(report.get("mode") or "imported")

    lines = [
        f"Check comparison (read-only; mode={mode})",
        f"project:   {_line(project.get('name') or '')} ({_line(project.get('id') or '')})",
    ]
    if report.get("worktree") is not None:
        lines.append(f"worktree:  {_line(report['worktree'])}")
    snapshot = report.get("snapshot")
    if isinstance(snapshot, Mapping):
        lines.append(f"snapshot:  {_line(snapshot.get('snapshot_id') or '')}")
        lines.append(f"origin:    {_line(snapshot.get('origin_root') or 'unknown')}")
        snap_proj = snapshot.get("project")
        if isinstance(snap_proj, Mapping):
            lines.append(f"source:    {_line(snap_proj.get('name') or '')} ({_line(snap_proj.get('id') or '')})")
    lines.append(f"note:      {_line(report.get('attestation_note') or ATTESTATION_NOTE)}")
    lines.append(
        "summary:   "
        f"compared={_line(summary.get('compared', len(items)))}, "
        f"reproduced={_line(summary.get('reproduced', 0))} "
        f"({_line(summary.get('reproduced_both_passed', 0))} both passed), "
        f"mismatch={_line(summary.get('mismatch', 0))}, "
        f"unknown={_line(summary.get('unknown', 0))}, "
        f"missing_local={_line(summary.get('missing_local', 0))}, "
        f"unmatched_local={_line(summary.get('unmatched_local', 0))}"
    )
    if report.get("truncated") is True:
        total = _line(report.get("total_exported", len(items)))
        lines.append(
            f"truncated: showing {len(items)} of {total} exported runs (limit={_line(report.get('limit'))})"
        )

    if not items:
        lines.extend(["", "No exported check runs to compare."])
        return "\n".join(lines)

    for item in items:
        if not isinstance(item, Mapping):
            continue
        exported = _as_mapping(item.get("exported"))
        raw_local = item.get("local")
        local = raw_local if isinstance(raw_local, Mapping) else None
        fields = _as_mapping(item.get("fields"))
        lines.extend([
            "",
            f"[{_verdict_label(item)}] profile={_line(item.get('profile_id') or '?')}",
            (
                f"  exported: {_line(exported.get('source_kind') or 'unknown')} "
                f"(claimed_origin={_line(exported.get('claimed_origin') or 'unknown')}, "
                f"run={_line(exported.get('run_id') or '?')})"
            ),
        ])
        if local is not None:
            lines.append(
                f"  local:    {_line(local.get('source_kind') or 'local_runner')} "
                f"(run={_line(local.get('run_id') or '?')})"
            )
        else:
            lines.append("  local:    none")
        for name in CORE_FIELDS:
            entry = _as_mapping(fields.get(name))
            match = entry.get("match")
            tag = "match" if match is True else "diff" if match is False else "unknown"
            reason = entry.get("reason")
            suffix = f" ({_line(reason)})" if match is None and reason else ""
            lines.append(
                f"  {name:<13} [{tag:<7}] exported={_fmt_opt(entry.get('exported'))}  "
                f"local={_fmt_opt(entry.get('local'))}{suffix}"
            )
        exp_out = _as_mapping(exported.get("output_sha256"))
        loc_out = _as_mapping(local.get("output_sha256")) if local is not None else {}
        digests_present = (
            exp_out.get("stdout"),
            exp_out.get("stderr"),
            loc_out.get("stdout"),
            loc_out.get("stderr"),
        )
        if any(value is not None for value in digests_present):
            lines.append(
                "  output_sha256 "
                f"stdout: exported={_fmt_opt(exp_out.get('stdout'))} local={_fmt_opt(loc_out.get('stdout'))}; "
                f"stderr: exported={_fmt_opt(exp_out.get('stderr'))} local={_fmt_opt(loc_out.get('stderr'))}"
            )
        diagnostic = item.get("diagnostic")
        if diagnostic is not None and str(diagnostic):
            lines.append(f"  diagnostic: {_line(diagnostic)}")
    return "\n".join(lines)
