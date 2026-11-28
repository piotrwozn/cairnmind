"""Static and runtime checks for the native Windows PowerShell installer (scripts/install-windows.ps1)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "install-windows.ps1"


def _powershell() -> str | None:
    return shutil.which("pwsh") or shutil.which("powershell")


def test_install_windows_script_exists_and_enforces_key_contracts():
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'COPILOT_SKIP_CLI_DOWNLOAD = "1"' in text
    assert "uv.lock" in text and "pyproject.toml" in text
    assert "CAIRNMIND_ARCADE_CONNECT_URL" in text
    assert "upgrade-in-progress" in text
    assert "doctor_attention" in text
    assert "cairnmind" in text
    assert "winget install EclipseAdoptium.Temurin.21.JDK" in text


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell runtime checks run on Windows")
def test_install_windows_parses_without_syntax_errors():
    ps = _powershell()
    assert ps, "PowerShell must be available on Windows"
    cmd = (
        "$errors = $null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{SCRIPT}', [ref]$null, [ref]$errors) | Out-Null; "
        "if ($errors -and $errors.Count -gt 0) { $errors | ForEach-Object { [Console]::Error.WriteLine($_.Message) }; exit 1 }"
    )
    res = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", cmd],
                         capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell runtime checks run on Windows")
def test_install_windows_help_exits_zero_and_mentions_pull_models():
    ps = _powershell()
    assert ps
    res = subprocess.run(
        [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT), "-Help"],
        capture_output=True, text=True, timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert "-PullModels" in res.stdout
    assert "CAIRNMIND_ARCADE_CONNECT_URL" in res.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell runtime checks run on Windows")
def test_install_windows_adds_the_copilot_extra_only_when_the_installed_configuration_has_a_profile(tmp_path):
    """#573: Get-CopilotProfileState asks the installed version; yes, no, or unreadable."""
    ps = _powershell()
    assert ps
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index("function Get-CopilotProfileState {")
    function = text[start:text.index("\n}\n", start) + 3]
    profile = '{"id": "gh", "client": "copilot", "label": "Copilot"}'
    codex = '{"id": "codex", "client": "codex", "label": "Codex"}'

    def state(preferences: str | None, python: str = sys.executable) -> str:
        home = tmp_path / "home"
        shutil.rmtree(home, ignore_errors=True)
        (home / "cockpit").mkdir(parents=True)
        if preferences is not None:
            (home / "cockpit" / "preferences.json").write_text(preferences)
        # As in the installer: a failed read writes to stderr, and under "Stop" that must not stop the upgrade.
        prelude = "$ErrorActionPreference = 'Stop'; Set-StrictMode -Version Latest\n"
        res = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", prelude + function + f"\nGet-CopilotProfileState '{python}'"],
                             env={**os.environ, "CAIRNMIND_HOME": str(home)}, capture_output=True, text=True, timeout=60)
        assert res.returncode == 0, res.stderr
        return res.stdout.strip()
    assert state(f'{{"version": 2, "profiles": [{codex}, {profile}]}}') == "yes"
    assert state(f'{{"version": 2, "profiles": [{codex}]}}') == "no"
    assert state(None) == "no"
    assert state(f'{{"version": 2, "profiles": [{profile}]}}', python=str(tmp_path / "missing.exe")) == "unreadable"
    assert state("{not json") == "unreadable"
    assert "$toolList -match" in text  # a fresh install never asks: no installed version means no extra
    # The installer acts on the answer once, before it installs.
    assert text.index("Get-CopilotProfileState $installedPython") < text.index("$packageSpec *> $installLog")
    assert '"$packageDir[copilot]"' in text and "--extra copilot" in text


@pytest.mark.skipif(sys.platform != "win32", reason="Upgrade-mark path check on Windows")
def test_install_windows_upgrade_mark_path_agrees_with_python(tmp_path):
    ps = _powershell()
    assert ps
    local_app = tmp_path / "LocalAppData"
    local_app.mkdir()
    env = {**os.environ, "LOCALAPPDATA": str(local_app)}
    # Evaluate Get-UpgradeMarkPath from the script source.
    snippet = (
        "$env:LOCALAPPDATA = '" + str(local_app) + "'\n"
        "$localAppData = $env:LOCALAPPDATA\n"
        "Join-Path (Join-Path (Join-Path $localAppData 'cairnmind') 'state') 'upgrade-in-progress'\n"
    )
    res = subprocess.run([ps, "-NoProfile", "-NonInteractive", "-Command", snippet],
                         env=env, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    ps_path = Path(res.stdout.strip())
    py = subprocess.run(
        [sys.executable, "-c", "from cairnmind.cli_cmds import upgrade_mark; print(upgrade_mark.mark_path())"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert py.returncode == 0, py.stderr
    assert ps_path == Path(py.stdout.strip())
