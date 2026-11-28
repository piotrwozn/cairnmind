"""Every workflow file parses, and ci.yml still has what its gate needs (#568).

A comment of ci.yml once lost its line and its marker and the file stopped parsing; nothing noticed, because
the other tests read it as text.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def load(path: Path) -> dict:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict), f"{path.name} is not a mapping"
    return document


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.yml")), ids=lambda path: path.name)
def test_every_workflow_file_parses(path):
    assert "jobs" in load(path), f"{path.name} has no jobs"


def test_ci_can_be_dispatched_and_holds_the_jobs_its_gate_needs():
    document = load(WORKFLOWS / "ci.yml")
    triggers = document.get("on", document.get(True))  # YAML 1.1 reads the key `on` as True
    assert "workflow_dispatch" in triggers
    jobs = document["jobs"]
    needs = jobs["full-tests"]["needs"]
    assert {"windows-fast-tests", "windows-arcade-tests", "tests", "coverage"} <= set(needs)
    assert set(needs) <= set(jobs), f"the gate needs jobs that do not exist: {sorted(set(needs) - set(jobs))}"
