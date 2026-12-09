"""Engineer Cockpit request schemas, provenance origin helpers, diffs, and redaction."""
from __future__ import annotations

import errno
import hashlib
import re
import unicodedata
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field

OriginCategory = Literal["ENGINE_VERIFIED", "HUMAN_REPO", "MCP_DEGRADED"]
OriginEvidence = Literal["verified", "human", "repo_ci", "degraded"]

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "private_key_block",
        re.compile(
            r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
            r"|-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
            r"(?:(?:\r?\n|\\n)[ \t]*(?:(?:Proc-Type|DEK-Info|Comment): [^\r\n\\]*"
            r"|[A-Za-z0-9+/]{16,}={0,2}|[A-Za-z0-9+/]{1,15}={1,2})[ \t]*(?=\r?\n|\\n|$))*"
        ),
    ),
    ("generic_api_token", re.compile(r"\b(?:sk-[A-Za-z0-9_\-]{20,}|ghp_[A-Za-z0-9]{20,})\b")),
    ("bearer_secret", re.compile(r"(?i)\b(?:bearer|authorization:\s*(?:basic|token))\s+[A-Za-z0-9._~+/=-]{24,}")),
)


def person_act_refused() -> HTTPException:
    """The refusal of what only a person's act may do: the sentence says where a person does it."""
    from cairnmind.terminal import person_proof
    return HTTPException(403, person_proof.PROOF_MISSING)


TASK_OF_A_PLAN_REFUSED = (
    "A task of a plan is saved by an agent with save_plan and confirmed in the workspace; "
    "the cockpit stores only a standalone proposed task."
)


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_origin(
    category: OriginCategory,
    origin_evidence: OriginEvidence,
    *,
    origin_client: str | None = None,
    source_label: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    default_details: dict[OriginCategory, str] = {
        "ENGINE_VERIFIED": "Directly verified by Cairnmind engine against immutable file hashes and quotes.",
        "HUMAN_REPO": "Authored directly by an engineer in UI or detected from repository files, PRs, or CI.",
        "MCP_DEGRADED": (
            "origin_evidence=degraded: written by an external MCP agent whose conversation history is "
            "unarchived and not directly verified by the engine."
        ),
    }
    return {
        "category": category,
        "origin_evidence": origin_evidence,
        "origin_client": origin_client,
        "source_label": source_label or origin_client or category.lower(),
        "detail": detail or default_details[category],
    }


def classify_record_origin(
    record: dict[str, Any],
    *,
    provenance_status: str = "VERIFIED",
) -> dict[str, Any]:
    """Derive unified `OriginMetadata` from a Cairnmind record or plan row."""
    raw_meta = record.get("metadata")
    meta = raw_meta if isinstance(raw_meta, dict) else {}
    origin_evidence = str(
        record.get("origin_evidence") or meta.get("origin_evidence") or ""
    ).lower()
    origin_client = record.get("origin_client") or meta.get("origin_client")
    origin_source = str(meta.get("origin") or meta.get("source_type") or "").lower()

    if origin_source == "cockpit":
        # Anyone who holds the cockpit's token can post it: an unreviewed proposal, not repository or CI evidence.
        return make_origin(
            "MCP_DEGRADED",
            "degraded",
            origin_client="cockpit",
            source_label="cockpit (unreviewed proposal)",
            detail="origin_evidence=degraded: proposed in the web cockpit and not reviewed by a person yet.",
        )

    if origin_evidence in {"anchored", "verified"} and origin_client == "external":
        return make_origin(
            "ENGINE_VERIFIED",
            "verified",
            origin_client="external",
            source_label="external (anchored)",
            detail=(
                "origin_history=unarchived, origin_evidence=anchored: external MCP write verified "
                "against current repository sources or check runs."
            ),
        )

    if (
        origin_evidence == "degraded"
        or str(origin_client or "").startswith("mcp:")
        or origin_client == "external"
    ):
        return make_origin(
            "MCP_DEGRADED",
            "degraded",
            origin_client=str(origin_client or "external"),
            source_label=f"{origin_client or 'external'} (degraded)",
        )

    if origin_source in {
        "workspace_form",
        "ui_human",
        "human",
        "code_comment",
        "adr",
        "git_trailer",
        "github_pr",
        "ci_scan",
        "local_user_review",
    } or meta.get("confirmation"):
        source_label = origin_source or "human-ui"
        ev: OriginEvidence = (
            "human"
            if origin_source in {"workspace_form", "ui_human", "human", "local_user_review"}
            else "repo_ci"
        )
        return make_origin(
            "HUMAN_REPO",
            ev,
            origin_client=str(origin_client or "human"),
            source_label=source_label,
        )

    if provenance_status == "VERIFIED" or record.get("status") == "confirmed":
        return make_origin(
            "ENGINE_VERIFIED",
            "verified",
            origin_client=str(origin_client or "cairnmind-engine"),
            source_label="cairnmind-engine",
        )

    return make_origin(
        "HUMAN_REPO",
        "repo_ci",
        origin_client=str(origin_client or "repo"),
        source_label=str(origin_client or "repo"),
    )


def classify_audit_origin(entry: dict[str, Any]) -> dict[str, Any]:
    client = str(entry.get("client") or "").lower()
    if client in {"external", "cursor", "cline"} or "degraded" in str(entry.get("message", "")).lower():
        return make_origin(
            "MCP_DEGRADED",
            "degraded",
            origin_client=entry.get("client") or "external",
            source_label=f"{entry.get('client') or 'external'} (degraded)",
        )
    if client in {"cairnmind-ui", "human", "ui-human", "github", "ci"}:
        return make_origin(
            "HUMAN_REPO",
            "human" if "ui" in client or "human" in client else "repo_ci",
            origin_client=entry.get("client") or "cairnmind-ui",
            source_label=entry.get("client") or "cairnmind-ui",
        )
    return make_origin(
        "ENGINE_VERIFIED",
        "verified",
        origin_client=entry.get("client") or "cairnmind-engine",
        source_label=entry.get("client") or "cairnmind-engine",
    )


def compute_snapshot_diff(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Compute a deterministic field-level diff between two version snapshots."""
    left = before or {}
    right = after or {}
    keys = sorted(set(left) | set(right))
    ignore = {"updated_at", "created_at", "file_fingerprints"}
    changes: list[dict[str, Any]] = []
    for key in keys:
        if key in ignore:
            continue
        in_left = key in left
        in_right = key in right
        if not in_left and in_right:
            changes.append({
                "field": key,
                "change_type": "added",
                "before": None,
                "after": deepcopy(right[key]),
            })
        elif in_left and not in_right:
            changes.append({
                "field": key,
                "change_type": "removed",
                "before": deepcopy(left[key]),
                "after": None,
            })
        elif left[key] != right[key]:
            changes.append({
                "field": key,
                "change_type": "modified",
                "before": deepcopy(left[key]),
                "after": deepcopy(right[key]),
            })
    return changes


def scan_and_redact_payload(
    payload: dict[str, Any],
    *,
    masker: Any | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run deterministic secret scanning and redaction gate over an export payload."""
    from cairnmind.memory.memory_published_secrets import _overlaps, _visible_with_map, visible_span
    from cairnmind.memory.secret_mask import MASK, Masker

    active_masker = masker if masker is not None else Masker()
    findings: list[dict[str, Any]] = []

    def scrub(value: Any, path: str) -> Any:
        if isinstance(value, str):
            visible, pos_map = _visible_with_map(value)
            taken_vis: list[tuple[int, int]] = []
            replacements: list[tuple[int, int, str]] = []
            for rule_name, pattern in SECRET_PATTERNS:
                rule_hit = False
                for match in pattern.finditer(visible):
                    vstart, vend = match.start(), match.end()
                    if vend <= vstart or _overlaps((vstart, vend), taken_vis):
                        continue
                    taken_vis.append((vstart, vend))
                    ostart, oend = visible_span(pos_map, vstart, vend)
                    replacements.append((ostart, oend, f"[REDACTED:{rule_name}]"))
                    rule_hit = True
                if rule_hit:
                    findings.append({
                        "rule": rule_name,
                        "location": path,
                        "action": "REDACTED",
                    })
            raw_taken = [(ostart, oend) for ostart, oend, _ in replacements]
            masker_kinds: set[str] = set()
            for mstart, mend, kind in sorted(active_masker.spans(value, fragments=False)):
                if mend <= mstart:
                    continue
                if any(s <= mstart and mend <= e for s, e in raw_taken):
                    continue
                if kind == "bearer_token" and _overlaps((mstart, mend), raw_taken):
                    continue
                replacements.append((mstart, mend, MASK))
                raw_taken.append((mstart, mend))
                masker_kinds.add(kind)
            for kind in sorted(masker_kinds):
                findings.append({
                    "rule": kind,
                    "location": path,
                    "action": "REDACTED",
                })
            if not replacements:
                return value
            replacements.sort(key=lambda item: (item[0], item[1]))
            pieces: list[str] = []
            cursor = 0
            for start, end, tag in replacements:
                if end <= cursor:
                    continue
                if start < cursor:
                    pieces.append(tag)
                else:
                    pieces.extend((value[cursor:start], tag))
                cursor = end
            pieces.append(value[cursor:])
            return "".join(pieces)
        if isinstance(value, list):
            return [scrub(item, f"{path}[{idx}]") for idx, item in enumerate(value)]
        if isinstance(value, dict):
            out: dict[Any, Any] = {}
            for k, v in value.items():
                sub = f"{path}.{k}" if path else str(k)
                clean_k = scrub(k, f"{sub}.$key") if isinstance(k, str) else k
                clean_v = scrub(v, sub)
                if isinstance(clean_k, str) and clean_k != k and (clean_k in out or clean_k in value):
                    idx = 2
                    while f"{clean_k}_{idx}" in out or f"{clean_k}_{idx}" in value:
                        idx += 1
                    clean_k = f"{clean_k}_{idx}"
                out[clean_k] = clean_v
            return out
        return value

    clean = scrub(deepcopy(payload), "")
    status = "REDACTED" if findings else "PASS"
    gate = {
        "status": status,
        "secrets_scanned": len(SECRET_PATTERNS),
        "secrets_redacted": len(findings),
        "findings": findings,
    }
    return clean, gate


MAX_UI_FILE_BYTES = 1_048_576


def _classify_ui_path_error(exc: BaseException) -> str:
    if isinstance(exc, ValueError):
        return "bad_request"
    if isinstance(exc, RuntimeError):
        return "forbidden"
    if isinstance(exc, OSError):
        if exc.errno in (errno.ENAMETOOLONG, errno.EINVAL) or getattr(exc, "winerror", None) in (123, 206):
            return "bad_request"
        if exc.errno in (errno.ELOOP, errno.EACCES, errno.EPERM):
            return "forbidden"
        return "not_found"
    return "bad_request"


def _resolve_ui_candidate(
    repo_root: str | Path,
    candidate_path: str | Path,
    *,
    ignore_matcher: Any = None,
    max_bytes: int = MAX_UI_FILE_BYTES,
    allow_in_root_absolute: bool = True,
    distinct_ignored_missing: bool = False,
) -> tuple[str, Path | None, str | None]:
    """Validate and resolve `candidate_path` inside `repo_root` against root, symlink/alias, secret, ignore, and size gates."""
    from cairnmind.memory.memory_paths import is_reserved_memory, origin_relative_parts
    from cairnmind.pal.path_spelling import (
        canonical_disk_path,
        has_alias,
        relative_on_disk,
        relative_path_within,
    )
    from cairnmind.pal.private_files import is_link
    from cairnmind.scip.ignore_rules import IgnoreMatcher
    from cairnmind.scip.ingest_walk import _is_secret, excluded_directory

    if not isinstance(candidate_path, (str, Path)):
        return "bad_request", None, None
    raw_str = str(candidate_path)
    if not raw_str.strip() or "\0" in raw_str:
        return "bad_request", None, None

    try:
        root = canonical_disk_path(repo_root)
        root_is_dir = root.is_dir()
    except (OSError, ValueError, RuntimeError) as exc:
        return _classify_ui_path_error(exc), None, None
    native_cand = Path(raw_str)
    if native_cand.is_absolute():
        if not allow_in_root_absolute:
            return "forbidden", None, None
        if not root_is_dir:
            return "missing_root", None, None
        try:
            raw_parts = origin_relative_parts(raw_str, root)
            if raw_parts:
                cur_raw = root
                for part in raw_parts:
                    cur_raw = cur_raw / part
                    if is_link(cur_raw):
                        return "forbidden", None, None
        except (OSError, ValueError, RuntimeError) as exc:
            return _classify_ui_path_error(exc), None, None
        rel_str = relative_path_within(native_cand, root)
        if not rel_str or rel_str == ".":
            return "forbidden", None, None
    else:
        win_cand = PureWindowsPath(raw_str)
        if PurePosixPath(raw_str).is_absolute() or win_cand.is_absolute() or win_cand.drive:
            return "forbidden", None, None
        norm = raw_str.replace("\\", "/").strip()
        p_rel = PurePosixPath(norm)
        if not norm or norm == "." or p_rel.is_absolute() or ".." in p_rel.parts:
            return "forbidden", None, None
        rel_str = p_rel.as_posix()

    if not root_is_dir:
        return "missing_root", None, None

    rel = Path(rel_str)
    if any(part.casefold() == ".git" for part in rel.parts):
        return "forbidden", None, None
    try:
        cur = root
        for part in rel.parts:
            cur = cur / part
            if is_link(cur):
                return "forbidden", None, None
        if has_alias(root / rel, root):
            return "forbidden", None, None

        nfc_rel_str = unicodedata.normalize("NFC", rel_str)
        if nfc_rel_str != rel_str and not (root / rel).exists():
            nfc_rel = Path(nfc_rel_str)
            if any(part.casefold() == ".git" for part in nfc_rel.parts):
                return "forbidden", None, None
            cur_nfc = root
            for part in nfc_rel.parts:
                cur_nfc = cur_nfc / part
                if is_link(cur_nfc):
                    return "forbidden", None, None
            if has_alias(root / nfc_rel, root):
                return "forbidden", None, None
            if (root / nfc_rel).exists():
                rel = nfc_rel

        raw_resolved = (root / rel).resolve()
        resolved = canonical_disk_path(raw_resolved)
        root_resolved = root.resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        err_status = _classify_ui_path_error(exc)
        return err_status, None, (rel.as_posix() if err_status == "not_found" else None)
    try:
        inside_raw = raw_resolved.is_relative_to(root_resolved)
        inside_canon = resolved.is_relative_to(root)
    except ValueError:
        return "forbidden", None, None
    try:
        if not inside_raw or not inside_canon or has_alias(resolved, root):
            return "forbidden", None, None
    except (OSError, ValueError, RuntimeError) as exc:
        err_status = _classify_ui_path_error(exc)
        return err_status, None, (rel.as_posix() if err_status == "not_found" else None)
    try:
        resolved_rel = resolved.relative_to(root)
    except ValueError:
        return "forbidden", None, None
    if (
        not resolved_rel.parts
        or unicodedata.normalize("NFC", resolved_rel.as_posix()).casefold()
        != unicodedata.normalize("NFC", rel.as_posix()).casefold()
    ):
        return "forbidden", None, None

    try:
        on_disk = relative_on_disk(resolved, root)
    except (OSError, ValueError, RuntimeError) as exc:
        err_status = _classify_ui_path_error(exc)
        return err_status, None, (rel.as_posix() if err_status == "not_found" else None)
    candidates = [rel, resolved_rel]
    if on_disk is not None:
        candidates.append(on_disk)
    matcher = ignore_matcher if ignore_matcher is not None else IgnoreMatcher(root)
    for r in candidates:
        if (
            any(part.casefold() == ".git" for part in r.parts)
            or _is_secret(r)
            or is_reserved_memory(r.as_posix())
            or any(excluded_directory(part) for part in r.parts[:-1])
        ):
            return "forbidden", None, None
    if any(matcher.is_ignored(r.as_posix()) for r in candidates):
        try:
            resolved_exists = resolved.exists()
        except (OSError, ValueError, RuntimeError):
            resolved_exists = False
        if distinct_ignored_missing and not resolved_exists:
            return "ignored_missing", None, None
        return "forbidden", None, None

    try:
        is_file = resolved.is_file()
    except (OSError, ValueError, RuntimeError) as exc:
        err_status = _classify_ui_path_error(exc)
        return err_status, None, (rel.as_posix() if err_status == "not_found" else None)
    if not is_file:
        return "not_found", None, rel.as_posix()
    rel_posix = (on_disk or resolved_rel).as_posix()
    try:
        if resolved.stat().st_size > max_bytes:
            return "too_large", None, rel_posix
    except OSError:
        return "not_found", None, rel.as_posix()
    return "ok", resolved, rel_posix


def resolve_safe_ui_file(
    repo_root: str | Path,
    candidate_path: str | Path,
    *,
    ignore_matcher: Any = None,
    max_bytes: int = MAX_UI_FILE_BYTES,
    allow_in_root_absolute: bool = True,
) -> tuple[Path, str] | None:
    """Resolve `candidate_path` fail-closed inside `repo_root` against root, symlink, secret, ignore, and size gates."""
    status, target, rel_posix = _resolve_ui_candidate(
        repo_root,
        candidate_path,
        ignore_matcher=ignore_matcher,
        max_bytes=max_bytes,
        allow_in_root_absolute=allow_in_root_absolute,
    )
    if status != "ok" or target is None or rel_posix is None:
        return None
    return target, rel_posix


def inspect_ui_file(
    repo_root: str | Path,
    candidate_path: str | Path,
    *,
    ignore_matcher: Any = None,
    max_bytes: int = MAX_UI_FILE_BYTES,
    allow_in_root_absolute: bool = False,
    distinct_ignored_missing: bool = False,
) -> tuple[str, str | None, bytes | None]:
    """Single gated UI file reader returning `(status, rel_posix, raw_bytes)`."""
    status, target, rel_posix = _resolve_ui_candidate(
        repo_root,
        candidate_path,
        ignore_matcher=ignore_matcher,
        max_bytes=max_bytes,
        allow_in_root_absolute=allow_in_root_absolute,
        distinct_ignored_missing=distinct_ignored_missing,
    )
    if status != "ok" or target is None or rel_posix is None:
        return status, rel_posix, None
    try:
        return "ok", rel_posix, target.read_bytes()
    except OSError:
        return "io_error", rel_posix, None


def safe_read_ui_file(
    repo_root: str | Path,
    candidate_path: str | Path,
    *,
    ignore_matcher: Any = None,
    max_bytes: int = MAX_UI_FILE_BYTES,
    allow_in_root_absolute: bool = True,
) -> tuple[str, bytes] | None:
    """Resolve and read a UI-safe repository file, returning `(rel_path, raw_bytes)` or None."""
    status, rel_posix, raw = inspect_ui_file(
        repo_root,
        candidate_path,
        ignore_matcher=ignore_matcher,
        max_bytes=max_bytes,
        allow_in_root_absolute=allow_in_root_absolute,
    )
    if status != "ok" or rel_posix is None or raw is None:
        return None
    return rel_posix, raw


def safe_file_fingerprint(
    repo_root: Path,
    relative_path: str,
    *,
    ignore_matcher: Any = None,
) -> tuple[bool, str | None]:
    """Check whether a relative repo path passes all UI file gates inside repo_root and return its SHA-256."""
    loaded = safe_read_ui_file(
        repo_root,
        relative_path,
        ignore_matcher=ignore_matcher,
        allow_in_root_absolute=False,
    )
    if loaded is None:
        return False, None
    _, raw = loaded
    return True, hashlib.sha256(raw).hexdigest()


# ---------------------------------------------------------------------------
# Request Schemas for Engineer Cockpit Endpoints
# ---------------------------------------------------------------------------

class UiAskRequest(BaseModel):
    query: str = Field(min_length=1, max_length=8000)
    scope: str | None = Field(default=None, max_length=1024)
    verifier_mode: Literal["auto", "strict", "fts_fallback"] = "auto"


class PlanStepInput(BaseModel):
    key: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=500)
    depends_on: list[str] = Field(default_factory=list)
    scope: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)


class CreatePlanRequest(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    goal: str = Field(default="", max_length=4000)
    status: Literal["draft", "active"] = "draft"
    external_ref: str | None = Field(default=None, max_length=256)
    constraints: list[str] = Field(default_factory=list)
    linked_files: list[str] = Field(default_factory=list)
    steps: list[PlanStepInput] = Field(default_factory=list)
    expected_version: int = Field(default=0, ge=0)


class UpdatePlanRequest(BaseModel):
    expected_version: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=300)
    goal: str | None = Field(default=None, max_length=4000)
    external_ref: str | None = Field(default=None, max_length=256)
    constraints: list[str] | None = None
    linked_files: list[str] | None = None
    steps: list[PlanStepInput] | None = None
    status: Literal["draft", "active", "archived"] | None = None


class PromotePlanRequest(BaseModel):
    expected_version: int = Field(ge=1)
    force: bool = False


class CreateTaskRequest(BaseModel):
    title: str = Field(min_length=1, max_length=500)
    step_key: str | None = Field(default=None, max_length=120)
    plan_id: str | None = Field(default=None, max_length=200)
    external_ref: str | None = Field(default=None, max_length=256)
    scope: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    status: Literal["draft", "proposed", "confirmed"] = "draft"
    expected_version: int = Field(default=0, ge=0)


class CreateFactRequest(BaseModel):
    kind: Literal["fact", "decision", "constraint"] = "fact"
    key: str = Field(min_length=1, max_length=160)
    title: str = Field(min_length=1, max_length=300)
    content: str = Field(min_length=1, max_length=4000)
    source_path: str | None = Field(default=None, max_length=1024)
    line_start: int = Field(default=1, ge=1)
    line_end: int = Field(default=20, ge=1)
    verbatim_quote: str = Field(default="", max_length=4000)
    expected_version: int = Field(default=0, ge=0)


class DecisionActionRequest(BaseModel):
    action: Literal["accept", "ignore"]


class CloneVersionRequest(BaseModel):
    source_version: int = Field(ge=1)
    title_suffix: str | None = Field(default=None, max_length=120)


class ExportSnapshotRequest(BaseModel):
    mode: Literal["team"] = "team"
    preview: bool = False


class SimulateConflictRequest(BaseModel):
    plan_id: str = Field(min_length=1, max_length=200)
    client: str = Field(default="codex-cli", max_length=120)


class SimulateFileEditRequest(BaseModel):
    file_path: str = Field(default="src/cairnmind/sessions.py", max_length=1024)
