"""Fast-tier unit tests for cairnmind.memory.check_init (zero ArcadeDB, zero subprocesses)."""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
from conftest import own_module

from cairnmind.memory import check_init, verification
from cairnmind.pal.path_spelling import canonical_disk_path


class _MiniStore:
    def __init__(self, root: Path) -> None:
        self.root = str(root)


def test_detect_python_uv_and_non_uv_and_dep_sources(tmp_path: Path) -> None:
    repo = tmp_path / "py_uv"
    repo.mkdir()
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (repo / "pyrightconfig.json").write_text("{}\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["Ruff>=0.9"]\n'
        '[project.optional-dependencies]\ndev = ["pytest-cov>=5", 123]\n'
        '[dependency-groups]\ntest = [{include-group = "dev"}, "pytest>=8", "!!!"]\n',
        encoding="utf-8",
    )
    detected, profiles, warnings = check_init.detect_check_profiles(repo)
    assert detected == ["python"]
    assert warnings == []
    assert list(profiles) == ["lint", "typecheck", "unit"]
    assert profiles["lint"]["argv"] == ["uv", "run", "--no-sync", "ruff", "check", "."]
    assert profiles["unit"]["argv"] == ["uv", "run", "--no-sync", "python", "-B", "-m", "pytest", "-q"]
    assert profiles["typecheck"]["argv"] == ["uv", "run", "--no-sync", "pyright"]
    for prof in profiles.values():
        assert set(prof) == {"argv", "cwd", "timeout_seconds", "output_limit_bytes", "extra_inputs"}
        assert prof["cwd"] == "." and prof["extra_inputs"] == []

    # [tool.uv] alone enables uv without uv.lock; non-uv uses bare commands + tests/ dir.
    plain = tmp_path / "py_plain"
    plain.mkdir()
    (plain / "tests").mkdir()
    (plain / "pyproject.toml").write_text("[tool.ruff]\n[tool.pyright]\n", encoding="utf-8")
    _, plain_profiles, _ = check_init.detect_check_profiles(plain)
    assert plain_profiles["lint"]["argv"] == ["ruff", "check", "."]
    assert plain_profiles["unit"]["argv"] == ["python3", "-B", "-m", "pytest", "-q"]
    assert plain_profiles["typecheck"]["argv"] == ["pyright"]

    tool_uv = tmp_path / "py_tool_uv"
    tool_uv.mkdir()
    (tool_uv / "pyproject.toml").write_text("[tool.uv]\n[tool.pytest.ini_options]\n", encoding="utf-8")
    _, uv_profiles, _ = check_init.detect_check_profiles(tool_uv)
    assert uv_profiles["unit"]["argv"] == ["uv", "run", "--no-sync", "python", "-B", "-m", "pytest", "-q"]


@pytest.mark.parametrize(
    ("lockfile", "expected_pm"),
    [(None, "npm"), ("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn")],
)
def test_detect_node_package_managers_and_stub_skip(tmp_path: Path, lockfile: str | None, expected_pm: str) -> None:
    repo = tmp_path / f"node_{expected_pm}"
    repo.mkdir()
    if lockfile is not None:
        (repo / lockfile).write_text("", encoding="utf-8")
    (repo / "package.json").write_text(
        json.dumps({"name": "web", "scripts": {"test": "vitest run", "lint": "eslint ."}}),
        encoding="utf-8",
    )
    detected, profiles, warnings = check_init.detect_check_profiles(repo)
    assert detected == ["node"] and warnings == []
    assert profiles["unit"]["argv"] == [expected_pm, "test"]
    assert profiles["lint"]["argv"] == [expected_pm, "run", "lint"]

    stub = tmp_path / f"node_stub_{expected_pm}"
    stub.mkdir()
    (stub / "package.json").write_text(
        json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1', "lint": "   "}}),
        encoding="utf-8",
    )
    det_stub, prof_stub, _ = check_init.detect_check_profiles(stub)
    assert det_stub == ["node"] and prof_stub == {}


def test_detect_go_rust_polyglot_and_empty(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert check_init.detect_check_profiles(empty) == ([], {}, [])

    poly = tmp_path / "poly"
    poly.mkdir()
    (poly / "pyproject.toml").write_text("[tool.ruff]\n[tool.pytest]\n", encoding="utf-8")
    (poly / "package.json").write_text(
        json.dumps({"scripts": {"test": "jest", "lint": "eslint ."}}),
        encoding="utf-8",
    )
    (poly / "go.mod").write_text("module example.com/poly\n", encoding="utf-8")
    (poly / "Cargo.toml").write_text('[package]\nname = "poly"\n', encoding="utf-8")
    detected, profiles, warnings = check_init.detect_check_profiles(poly)
    assert detected == ["python", "node", "go", "rust"] and warnings == []
    assert list(profiles) == ["go-unit", "lint", "node-lint", "node-unit", "rust-unit", "unit"]
    assert profiles["go-unit"]["argv"] == ["go", "test", "./..."]
    assert profiles["rust-unit"]["argv"] == ["cargo", "test"]
    assert profiles["node-unit"]["argv"] == ["npm", "test"]
    assert profiles["node-lint"]["argv"] == ["npm", "run", "lint"]

    go_only = tmp_path / "go_only"
    go_only.mkdir()
    (go_only / "go.mod").write_text("module example.com/g\n", encoding="utf-8")
    assert list(check_init.detect_check_profiles(go_only)[1]) == ["unit"]

    rust_only = tmp_path / "rust_only"
    rust_only.mkdir()
    (rust_only / "Cargo.toml").write_text('[package]\nname = "r"\n', encoding="utf-8")
    assert list(check_init.detect_check_profiles(rust_only)[1]) == ["unit"]

    with pytest.raises(ValueError, match="existing directory"):
        check_init.detect_check_profiles(tmp_path / "missing")


def test_detect_skips_invalid_oversized_nonregular_and_symlink_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "bad"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("not = [valid\n", encoding="utf-8")
    (repo / "package.json").write_text("{bad json", encoding="utf-8")
    detected, profiles, warnings = check_init.detect_check_profiles(repo)
    assert detected == [] and profiles == {}
    assert any("pyproject.toml: invalid TOML" in w for w in warnings)
    assert any("package.json: invalid JSON" in w for w in warnings)

    # Non-dict JSON and invalid UTF-8
    (repo / "package.json").write_text("[]", encoding="utf-8")
    (repo / "pyproject.toml").write_bytes(b"\xff\xfe")
    _, _, warnings2 = check_init.detect_check_profiles(repo)
    assert any("expected a JSON object" in w for w in warnings2)
    assert any("invalid UTF-8" in w for w in warnings2)

    # Oversized (> MAX_CONFIG_BYTES) skipped
    (repo / "pyproject.toml").write_bytes(b"#" * (check_init.MAX_CONFIG_BYTES + 1))
    (repo / "package.json").unlink()
    _, _, warnings3 = check_init.detect_check_profiles(repo)
    assert any("262144-byte limit" in w for w in warnings3)

    # Non-regular file (directory named pyproject.toml)
    (repo / "pyproject.toml").unlink()
    (repo / "pyproject.toml").mkdir()
    _, _, warnings4 = check_init.detect_check_profiles(repo)
    assert any("pyproject.toml" in w for w in warnings4)
    (repo / "pyproject.toml").rmdir()

    # Symlinked config skipped (simulated without platform-specific skips)
    py_path = canonical_disk_path(repo) / "pyproject.toml"
    py_path.write_text("[tool.ruff]\n", encoding="utf-8")
    monkeypatch.setattr(check_init, "is_link", lambda p: Path(p) == py_path)
    _, _, warnings5 = check_init.detect_check_profiles(repo)
    assert any("symbolic links are not read" in w for w in warnings5)

    # Config resolving outside root skipped
    monkeypatch.setattr(check_init, "is_link", lambda p: False)
    monkeypatch.setattr(check_init, "path_within", lambda p, d: Path(p) != py_path)
    _, _, warnings6 = check_init.detect_check_profiles(repo)
    assert any("resolves outside project root" in w for w in warnings6)

    # OSError while opening config produces warning
    monkeypatch.setattr(check_init, "path_within", lambda p, d: True)
    monkeypatch.setattr(
        check_init, "open_no_follow", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied"))
    )
    _, _, warnings7 = check_init.detect_check_profiles(repo)
    assert any("could not read file" in w and "denied" in w for w in warnings7)

    # Non-dict project/tool/scripts/dependencies ignored safely
    monkeypatch.undo()
    (repo / "pyproject.toml").write_text('tool = "bad"\nproject = "bad"\ndependency-groups = "bad"\n', encoding="utf-8")
    (repo / "package.json").write_text('{"scripts": "bad"}', encoding="utf-8")
    det8, prof8, warn8 = check_init.detect_check_profiles(repo)
    assert det8 == ["python", "node"] and prof8 == {} and warn8 == []


def test_render_checks_toml_validation_and_round_trip(monkeypatch: pytest.MonkeyPatch) -> None:
    assert check_init.render_checks_toml({}) == ""
    valid = {
        "z.dot": {
            "argv": ["echo", 'hello "world" \\ ok'],
            "cwd": ".",
            "timeout_seconds": 60,
            "output_limit_bytes": 1024,
            "extra_inputs": ["dist/*.bin"],
        },
        "a-1": {
            "argv": ["go", "test", "./..."],
            "cwd": ".",
            "timeout_seconds": 300,
            "output_limit_bytes": 2_097_152,
            "extra_inputs": [],
        },
    }
    toml_text = check_init.render_checks_toml(valid)
    assert "\r" not in toml_text and toml_text.endswith("\n")
    assert '[checks."z.dot"]' in toml_text and "[checks.a-1]" in toml_text
    assert toml_text.index("[checks.a-1]") < toml_text.index('[checks."z.dot"]')
    assert tomllib.loads(toml_text) == {"checks": valid}

    base = valid["a-1"]
    for bad in (
        {"bad name!": base},
        {"a": {**base, "extra": 1}},
        {"a": {**base, "argv": []}},
        {"a": {**base, "argv": ["ok\x00bad"]}},
        {"a": {**base, "argv": ["ok\x7fbad"]}},
        {"a": {**base, "argv": ["\ud800"]}},
        {"a": {**base, "cwd": ""}},
        {"a": {**base, "timeout_seconds": True}},
        {"a": {**base, "timeout_seconds": 0}},
        {"a": {**base, "output_limit_bytes": False}},
        {"a": {**base, "output_limit_bytes": 0}},
        {"a": {**base, "extra_inputs": [""]}},
    ):
        with pytest.raises(ValueError):
            check_init.render_checks_toml(bad)

    own_module(monkeypatch, check_init, "tomllib", loads=lambda _s: {"checks": {}})
    with pytest.raises(ValueError, match="round-trip"):
        check_init.render_checks_toml({"a": base})

    monkeypatch.undo()
    with pytest.raises(ValueError, match="Invalid check profile name"):
        check_init._add_profile({}, "bad name!", "x", ["echo"])


def test_init_checks_dry_run_write_force_legacy_symlinks_and_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    canon = canonical_disk_path(repo)

    # Empty repo writes nothing even with write=True.
    empty_res = check_init.init_checks(repo, write=True)
    assert empty_res["written"] is False and empty_res["exists"] is False
    assert empty_res["note"] and "No supported ecosystem" in empty_res["note"]
    assert not (canon / ".cairnmind").exists()
    assert "0 profiles" in check_init.render_init_checks(empty_res)

    # Dry run writes nothing.
    (repo / "go.mod").write_text("module example.com/p\n", encoding="utf-8")
    dry = check_init.init_checks(repo, write=False)
    assert dry["written"] is False and dry["exists"] is False and dry["detected"] == ["go"]
    assert not (canon / ".cairnmind").exists()
    dry_text = check_init.render_init_checks(dry)
    assert "Dry run — would write" in dry_text and "(1 profile)" in dry_text and "[checks.unit]" in dry_text

    # Write creates LF-only valid TOML loadable by verification.load_profiles, with no leftover temp files.
    written = check_init.init_checks(repo, write=True)
    target = canon / ".cairnmind" / "checks.toml"
    assert written["written"] is True and written["exists"] is True and target.is_file()
    raw = target.read_bytes()
    assert b"\r" not in raw and raw.decode("utf-8") == written["content"]
    assert [p.name for p in (canon / ".cairnmind").iterdir()] == ["checks.toml"]
    monkeypatch.setattr(verification, "_root", lambda s, pid, wt=None: canon)
    loaded = verification.load_profiles(_MiniStore(canon), "p1")
    assert {k: {fk: fv for fk, fv in v.items() if fk not in {"id", "hash"}} for k, v in loaded.items()} == written[
        "profiles"
    ]
    assert "Wrote " in check_init.render_init_checks(written) and "[checks.unit]" not in check_init.render_init_checks(
        written
    )

    # Overwrite refused without force, succeeds with force.
    with pytest.raises(ValueError, match="pass --force to overwrite"):
        check_init.init_checks(repo, write=True, force=False)
    (repo / "Cargo.toml").write_text('[package]\nname = "p"\n', encoding="utf-8")
    forced = check_init.init_checks(repo, write=True, force=True)
    assert forced["written"] is True and "rust-unit" in forced["profiles"]
    assert "[checks.rust-unit]" in target.read_text(encoding="utf-8")

    # Legacy .devbrain/checks.toml refused EVEN WITH force=True!
    legacy_repo = tmp_path / "legacy"
    legacy_repo.mkdir()
    (legacy_repo / "go.mod").write_text("module example.com/l\n", encoding="utf-8")
    (legacy_repo / ".devbrain").mkdir()
    (legacy_repo / ".devbrain" / "checks.toml").write_text('[checks.old]\nargv = ["true"]\n', encoding="utf-8")
    leg_dry = check_init.init_checks(legacy_repo, write=False)
    assert leg_dry["exists"] is True and leg_dry["note"] and ".devbrain/checks.toml" in leg_dry["note"]
    with pytest.raises(ValueError, match="even with --force"):
        check_init.init_checks(legacy_repo, write=True, force=True)
    assert not (legacy_repo / ".cairnmind" / "checks.toml").exists()

    # Symlink / wrong-type / escape refusals.
    cfg_dir = canon / ".cairnmind"
    monkeypatch.setattr(check_init, "is_link", lambda p: Path(p) == cfg_dir)
    with pytest.raises(ValueError, match=r"\.cairnmind must not be a symbolic link"):
        check_init.init_checks(repo, write=True, force=True)

    monkeypatch.setattr(check_init, "is_link", lambda p: Path(p) == target)
    with pytest.raises(ValueError, match=r"checks\.toml must not be a symbolic link"):
        check_init.init_checks(repo, write=True, force=True)

    monkeypatch.setattr(check_init, "is_link", lambda p: False)
    monkeypatch.setattr(check_init, "path_within", lambda p, d: Path(p) != cfg_dir)
    with pytest.raises(ValueError, match="stay inside"):
        check_init.init_checks(repo, write=True, force=True)

    monkeypatch.setattr(check_init, "path_within", lambda p, d: Path(p) != target)
    with pytest.raises(ValueError, match="stay inside"):
        check_init.init_checks(repo, write=True, force=True)

    monkeypatch.undo()
    target.unlink()
    target.mkdir()
    with pytest.raises(ValueError, match="is a directory"):
        check_init.init_checks(repo, write=True, force=True)
    target.rmdir()
    cfg_dir.rmdir()
    cfg_dir.write_text("file", encoding="utf-8")
    with pytest.raises(ValueError, match="not a directory"):
        check_init.init_checks(repo, write=True, force=True)

    # render_init_checks sanitizes ANSI escapes in target, detected, warnings, note, content.
    rendered = check_init.render_init_checks({
        "target": "t\x1b[31m",
        "detected": ["go\x1b[1m"],
        "profiles": {"a": {}, "b": {}},
        "warnings": ["w\x1b[2m"],
        "note": "n\x1b[3m",
        "content": "c\x1b[4m\n",
        "written": False,
    })
    assert "\x1b" not in rendered and "(2 profiles)" in rendered
    assert "Warning: w\\x1b[2m" in rendered and "Note: n\\x1b[3m" in rendered
