"""Validate the repository's self-hosting `.cairnmind/checks.toml` profile definitions."""
from __future__ import annotations

import math
import re
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath

from cairnmind.memory import verification

ROOT = Path(__file__).resolve().parent.parent
CHECKS_FILE = ROOT / ".cairnmind" / "checks.toml"
LEGACY_CHECKS_FILE = ROOT / ".devbrain" / "checks.toml"
ALLOWED_PROFILE_KEYS = frozenset({"argv", "cwd", "timeout_seconds", "output_limit_bytes", "extra_inputs"})

EXPECTED_PROFILES = {
    "lint": {
        "argv": ["uv", "run", "--no-sync", "ruff", "check", "src", "tests", "scripts", "hatch_build.py"],
        "timeout_seconds": 120,
        "output_limit_bytes": 2097152,
    },
    "unit": {
        "argv": [
            "uv", "run", "--no-sync", "python", "-B", "-m", "pytest",
            "-m", "not arcade and not tmux", "-q",
        ],
        "timeout_seconds": 600,
        "output_limit_bytes": 5242880,
    },
    "typecheck": {
        "argv": ["uv", "run", "--no-sync", "pyright"],
        "timeout_seconds": 300,
        "output_limit_bytes": 2097152,
    },
}


def _is_portable_arg(arg: str) -> bool:
    return (
        bool(arg)
        and "\0" not in arg
        and "\\" not in arg
        and not arg.startswith("~")
        and not re.match(r"^[A-Za-z]:", arg)
        and not Path(arg).is_absolute()
        and not PurePosixPath(arg).is_absolute()
        and not PureWindowsPath(arg).is_absolute()
    )


def test_repo_checks_toml_file_and_raw_keys() -> None:
    assert CHECKS_FILE.is_file()
    assert not LEGACY_CHECKS_FILE.exists()
    raw = CHECKS_FILE.read_bytes()
    assert b"\r" not in raw, ".cairnmind/checks.toml must use LF line endings (.gitattributes * -text)"
    document = tomllib.loads(raw.decode("utf-8"))
    assert set(document) == {"checks"}
    checks = document["checks"]
    assert isinstance(checks, dict)
    assert set(checks) == set(EXPECTED_PROFILES)
    for name, entry in checks.items():
        assert isinstance(entry, dict), f"profile {name} must be a table"
        assert set(entry) <= ALLOWED_PROFILE_KEYS, f"unexpected keys in {name}: {set(entry) - ALLOWED_PROFILE_KEYS}"


def test_repo_checks_toml_loads_portable_profiles(monkeypatch) -> None:
    monkeypatch.setattr(verification, "_root", lambda store, pid, wt=None: ROOT.resolve())
    profiles = verification.load_profiles(object(), "cairnmind")
    assert set(profiles) == set(EXPECTED_PROFILES)
    assert verification.declared_check_names(ROOT) == list(EXPECTED_PROFILES)

    for name, expected in EXPECTED_PROFILES.items():
        profile = profiles[name]
        assert profile["id"] == name
        assert profile["cwd"] == "."
        assert profile["extra_inputs"] == []
        argv = profile["argv"]
        assert isinstance(argv, list) and argv[:3] == ["uv", "run", "--no-sync"]
        assert all(isinstance(arg, str) and _is_portable_arg(arg) for arg in argv)
        assert argv == expected["argv"]

        timeout = profile["timeout_seconds"]
        assert type(timeout) in (int, float) and math.isfinite(timeout) and 0 < timeout <= 86400
        assert timeout == expected["timeout_seconds"]

        limit = profile["output_limit_bytes"]
        assert type(limit) is int and 1 <= limit <= verification.MAX_OUTPUT_BYTES
        assert limit == expected["output_limit_bytes"]

        assert re.fullmatch(r"[0-9a-f]{64}", profile["hash"])
