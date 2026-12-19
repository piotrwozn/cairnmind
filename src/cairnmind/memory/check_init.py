"""Read-only-by-default check profile detection and `.cairnmind/checks.toml` generator.

This module inspects standard repository manifest files (``pyproject.toml``,
``package.json``, ``go.mod``, ``Cargo.toml``) up to a strict byte limit without
executing any subprocess or following symbolic links.  Generated profiles use
strictly portable commands with no machine-specific absolute paths.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from cairnmind.pal.path_spelling import canonical_disk_path, path_within
from cairnmind.pal.private_files import atomic_replace, fsync_directory, is_link, open_no_follow
from cairnmind.pal.terminal_safe import safe_text
from cairnmind.storage.sql import PROFILE_NAME

MAX_CONFIG_BYTES = 262_144
DEFAULT_TIMEOUT = 300
DEFAULT_OUTPUT_LIMIT = 2_097_152

_MAX_TIMEOUT = 86_400
_MAX_OUTPUT_LIMIT = 10 * 1024 * 1024
_NPM_NO_TEST_STUB = "Error: no test specified"
_BARE_TOML_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_DEP_NAME = re.compile(r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_PROFILE_KEYS = frozenset({"argv", "cwd", "timeout_seconds", "output_limit_bytes", "extra_inputs"})


def _normalize_dep(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _python_dep_names(document: Mapping[str, Any]) -> set[str]:
    names: set[str] = set()
    entries: list[object] = []
    project = document.get("project")
    if isinstance(project, Mapping):
        deps = project.get("dependencies")
        if isinstance(deps, list):
            entries.extend(deps)
        optional = project.get("optional-dependencies")
        if isinstance(optional, Mapping):
            for group in optional.values():
                if isinstance(group, list):
                    entries.extend(group)
    dep_groups = document.get("dependency-groups")
    if isinstance(dep_groups, Mapping):
        for group in dep_groups.values():
            if isinstance(group, list):
                entries.extend(group)
    for item in entries:
        if isinstance(item, str):
            match = _DEP_NAME.match(item)
            if match:
                names.add(_normalize_dep(match.group(1)))
    return names


def _safe_child(root: Path, name: str) -> Path | None:
    candidate = root / name
    if not os.path.lexists(candidate) or is_link(candidate):
        return None
    if not path_within(candidate, root):
        return None
    return candidate


def _is_regular_file(root: Path, name: str) -> bool:
    candidate = _safe_child(root, name)
    if candidate is None:
        return False
    try:
        return stat.S_ISREG(candidate.lstat().st_mode)
    except OSError:
        return False


def _is_real_dir(root: Path, name: str) -> bool:
    candidate = _safe_child(root, name)
    if candidate is None:
        return False
    try:
        return stat.S_ISDIR(candidate.lstat().st_mode)
    except OSError:
        return False


def _read_bounded_text(root: Path, name: str, warnings: list[str]) -> str | None:
    candidate = root / name
    if not os.path.lexists(candidate):
        return None
    if is_link(candidate):
        warnings.append(f"Skipped {name}: symbolic links are not read.")
        return None
    if not path_within(candidate, root):
        warnings.append(f"Skipped {name}: resolves outside project root.")
        return None
    try:
        fd = open_no_follow(candidate, os.O_RDONLY, private_on_create=False)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                warnings.append(f"Skipped {name}: not a regular file.")
                return None
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        warnings.append(f"Skipped {name}: could not read file ({safe_text(exc, limit=160)}).")
        return None
    if len(raw) > MAX_CONFIG_BYTES:
        warnings.append(f"Skipped {name}: exceeds {MAX_CONFIG_BYTES}-byte limit.")
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        warnings.append(f"Skipped {name}: invalid UTF-8 ({safe_text(exc.reason, limit=120)}).")
        return None


def _make_profile(argv: list[str]) -> dict[str, Any]:
    return {
        "argv": argv,
        "cwd": ".",
        "timeout_seconds": DEFAULT_TIMEOUT,
        "output_limit_bytes": DEFAULT_OUTPUT_LIMIT,
        "extra_inputs": [],
    }


def _add_profile(profiles: dict[str, dict[str, Any]], preferred: str, prefix: str, argv: list[str]) -> None:
    name = preferred if preferred not in profiles else f"{prefix}-{preferred}"
    if not PROFILE_NAME.fullmatch(name):
        raise ValueError(f"Invalid check profile name: {name!r}")
    profiles[name] = _make_profile(argv)


def _require_existing_dir(root: Path) -> Path:
    canon = canonical_disk_path(root)
    if not canon.is_dir():
        raise ValueError("Check init target must be an existing directory")
    return canon


def detect_check_profiles(root: Path) -> tuple[list[str], dict[str, dict[str, Any]], list[str]]:
    """Detect portable check profiles under ``root`` without running any command."""
    canon_root = _require_existing_dir(root)
    detected: list[str] = []
    profiles: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []

    pyproject_text = _read_bounded_text(canon_root, "pyproject.toml", warnings)
    if pyproject_text is not None:
        try:
            pyproject = tomllib.loads(pyproject_text)
        except tomllib.TOMLDecodeError as exc:
            warnings.append(f"Skipped pyproject.toml: invalid TOML ({safe_text(exc, limit=160)}).")
            pyproject = None
        if pyproject is not None:
            detected.append("python")
            raw_tool = pyproject.get("tool")
            tool = raw_tool if isinstance(raw_tool, dict) else {}
            deps = _python_dep_names(pyproject)
            use_uv = _is_regular_file(canon_root, "uv.lock") or "uv" in tool
            runner = ["uv", "run", "--no-sync"] if use_uv else []
            if "ruff" in tool or "ruff" in deps:
                _add_profile(profiles, "lint", "python", [*runner, "ruff", "check", "."])
            if "pytest" in tool or _is_real_dir(canon_root, "tests") or "pytest" in deps:
                pytest_argv = (
                    ["uv", "run", "--no-sync", "python", "-B", "-m", "pytest", "-q"]
                    if use_uv
                    else ["python3", "-B", "-m", "pytest", "-q"]
                )
                _add_profile(profiles, "unit", "python", pytest_argv)
            if "pyright" in tool or _is_regular_file(canon_root, "pyrightconfig.json"):
                _add_profile(profiles, "typecheck", "python", [*runner, "pyright"])

    package_text = _read_bounded_text(canon_root, "package.json", warnings)
    if package_text is not None:
        try:
            package = json.loads(package_text)
        except json.JSONDecodeError as exc:
            warnings.append(f"Skipped package.json: invalid JSON ({safe_text(exc, limit=160)}).")
            package = None
        else:
            if not isinstance(package, dict):
                warnings.append("Skipped package.json: expected a JSON object.")
                package = None
        if package is not None:
            detected.append("node")
            if _is_regular_file(canon_root, "pnpm-lock.yaml"):
                pm = "pnpm"
            elif _is_regular_file(canon_root, "yarn.lock"):
                pm = "yarn"
            else:
                pm = "npm"
            raw_scripts = package.get("scripts")
            scripts = raw_scripts if isinstance(raw_scripts, dict) else {}
            test_script = scripts.get("test")
            if (
                isinstance(test_script, str)
                and test_script.strip()
                and _NPM_NO_TEST_STUB not in test_script
            ):
                _add_profile(profiles, "unit", "node", [pm, "test"])
            lint_script = scripts.get("lint")
            if isinstance(lint_script, str) and lint_script.strip():
                _add_profile(profiles, "lint", "node", [pm, "run", "lint"])

    if _is_regular_file(canon_root, "go.mod"):
        detected.append("go")
        _add_profile(profiles, "unit", "go", ["go", "test", "./..."])

    if _is_regular_file(canon_root, "Cargo.toml"):
        detected.append("rust")
        _add_profile(profiles, "unit", "rust", ["cargo", "test"])

    return detected, dict(sorted(profiles.items())), warnings


def _toml_string(value: str) -> str:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError("TOML string values cannot contain control characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("TOML string values must be valid UTF-8") from exc
    return json.dumps(value, ensure_ascii=False)


def _toml_key(name: str) -> str:
    if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
        raise ValueError(f"Invalid check profile name: {name!r}")
    return name if _BARE_TOML_KEY.fullmatch(name) else _toml_string(name)


def _toml_string_array(items: list[str]) -> str:
    return "[" + ", ".join(_toml_string(item) for item in items) + "]"


def render_checks_toml(profiles: Mapping[str, Mapping[str, Any]]) -> str:
    """Render validated profiles as deterministic LF TOML and verify round-trip."""
    if not profiles:
        return ""
    lines = [
        "# Named local check profiles for Cairnmind (`cairnmind check run <project> <profile> --task <id>`).",
        "# Review every command before committing; Cairnmind never executes checks automatically.",
    ]
    expected: dict[str, dict[str, Any]] = {}
    for name in sorted(profiles):
        key = _toml_key(name)
        raw = profiles[name]
        if not isinstance(raw, Mapping) or set(raw) != _PROFILE_KEYS:
            raise ValueError(f"Invalid check profile shape: {name}")
        argv = raw["argv"]
        cwd = raw["cwd"]
        timeout = raw["timeout_seconds"]
        limit = raw["output_limit_bytes"]
        extra_inputs = raw["extra_inputs"]
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
            raise ValueError(f"Check profile {name} requires a non-empty argv string list")
        if not isinstance(cwd, str) or not cwd:
            raise ValueError(f"Check profile {name} requires a non-empty cwd string")
        if type(timeout) is not int or not 0 < timeout <= _MAX_TIMEOUT:
            raise ValueError(f"Check profile {name} timeout_seconds out of range")
        if type(limit) is not int or not 0 < limit <= _MAX_OUTPUT_LIMIT:
            raise ValueError(f"Check profile {name} output_limit_bytes out of range")
        if not isinstance(extra_inputs, list) or not all(isinstance(x, str) and x for x in extra_inputs):
            raise ValueError(f"Check profile {name} extra_inputs must be a list of non-empty strings")
        lines.extend((
            "",
            f"[checks.{key}]",
            f"argv = {_toml_string_array(argv)}",
            f"cwd = {_toml_string(cwd)}",
            f"timeout_seconds = {timeout}",
            f"output_limit_bytes = {limit}",
            f"extra_inputs = {_toml_string_array(extra_inputs)}",
        ))
        expected[name] = {
            "argv": list(argv),
            "cwd": cwd,
            "timeout_seconds": timeout,
            "output_limit_bytes": limit,
            "extra_inputs": list(extra_inputs),
        }
    rendered = "\n".join(lines) + "\n"
    parsed = tomllib.loads(rendered)
    if parsed != {"checks": expected}:
        raise ValueError("Rendered checks.toml failed round-trip verification")
    return rendered


def init_checks(root: Path, *, write: bool = False, force: bool = False) -> dict[str, Any]:
    """Preview (default) or atomically write ``.cairnmind/checks.toml`` under ``root``."""
    canon_root = _require_existing_dir(root)
    config_dir = canon_root / ".cairnmind"
    target = config_dir / "checks.toml"
    legacy_dir = canon_root / ".devbrain"
    legacy_target = legacy_dir / "checks.toml"

    config_dir_is_link = is_link(config_dir)
    target_exists = (not config_dir_is_link) and (is_link(target) or os.path.lexists(target))
    legacy_exists = is_link(legacy_target) or legacy_target.exists()

    detected, profiles, warnings = detect_check_profiles(canon_root)
    content = render_checks_toml(profiles)
    note: str | None = None
    if not profiles:
        note = (
            "No supported ecosystem detected (checked pyproject.toml, package.json, go.mod, Cargo.toml). "
            "Nothing written."
        )
    elif legacy_exists and not write:
        note = (
            "Legacy .devbrain/checks.toml exists; remove or move it to .cairnmind/checks.toml "
            "before writing."
        )

    result: dict[str, Any] = {
        "root": str(canon_root),
        "target": str(target),
        "exists": target_exists or legacy_exists,
        "detected": detected,
        "profiles": profiles,
        "content": content,
        "written": False,
        "warnings": warnings,
        "note": note,
    }
    if not write or not profiles:
        return result
    if legacy_exists:
        raise ValueError(
            "Legacy check profiles exist at .devbrain/checks.toml; remove or rename it to "
            ".cairnmind/checks.toml before writing (refused even with --force to avoid conflicting "
            "declarations)"
        )
    if config_dir_is_link:
        raise ValueError(".cairnmind must not be a symbolic link")
    if os.path.lexists(config_dir):
        if not config_dir.is_dir():
            raise ValueError(".cairnmind exists and is not a directory")
        if not path_within(config_dir, canon_root):
            raise ValueError(".cairnmind must stay inside the project root")
    if is_link(target):
        raise ValueError(".cairnmind/checks.toml must not be a symbolic link")
    if os.path.lexists(target):
        if target.is_dir():
            raise ValueError(".cairnmind/checks.toml exists and is a directory")
        if not path_within(target, canon_root):
            raise ValueError(".cairnmind/checks.toml must stay inside the project root")
        if not force:
            raise ValueError("Check profiles already exist at .cairnmind/checks.toml; pass --force to overwrite")

    config_dir.mkdir(exist_ok=True)
    tmp = config_dir / f".checks.toml.cairnmind-{secrets.token_hex(8)}.tmp"
    fd = open_no_follow(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, private_on_create=False)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        atomic_replace(tmp, target)
        fsync_directory(config_dir)
    finally:
        tmp.unlink(missing_ok=True)

    result["written"] = True
    result["exists"] = True
    return result


def render_init_checks(result: Mapping[str, Any]) -> str:
    """Render a sanitized text summary of ``init_checks`` output."""
    target = safe_text(result.get("target", ""))
    raw_profiles = result.get("profiles")
    count = len(raw_profiles) if isinstance(raw_profiles, Mapping) else 0
    noun = "profile" if count == 1 else "profiles"
    if result.get("written"):
        header = f"Wrote {target} ({count} {noun})."
    elif count > 0:
        header = f"Dry run — would write {target} ({count} {noun}). Pass --write to save."
    else:
        header = f"Dry run — {target} not written (0 profiles)."
    lines = [header]
    raw_detected = result.get("detected")
    if isinstance(raw_detected, list) and raw_detected:
        lines.append("Detected: " + ", ".join(safe_text(item) for item in raw_detected))
    raw_warnings = result.get("warnings")
    if isinstance(raw_warnings, list):
        for warning in raw_warnings:
            lines.append(f"Warning: {safe_text(warning)}")
    note = result.get("note")
    if isinstance(note, str) and note:
        lines.append(f"Note: {safe_text(note)}")
    content = result.get("content")
    if isinstance(content, str) and content and not result.get("written"):
        lines.extend(("", safe_text(content).rstrip("\n")))
    return "\n".join(lines)
