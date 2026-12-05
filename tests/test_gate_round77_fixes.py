"""Regression tests for Round 77 hardening (#863): evidence_states & impact NFD/NFC and case parity."""
from __future__ import annotations

import os
import subprocess
import sys
import unicodedata
from pathlib import Path

import pytest

from cairnmind.config import Settings
from cairnmind.memory import evidence, impact, impact_docs
from cairnmind.memory.code_decisions import _text_sha256
from cairnmind.memory.symbol_anchor import resolve_symbol_anchor
from cairnmind.scip import ingest
from cairnmind.store import Store


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return res.stdout.strip()


def test_evidence_states_handles_nfd_nfc_symbol_and_comment_anchors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nfd_name = unicodedata.normalize("NFD", "caf\u00e9.py")
    nfc_name = unicodedata.normalize("NFC", "caf\u00e9.py")
    code = "def brew() -> int:\n    # DECISION: Always return one.\n    return 1\n"

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / (nfd_name if sys.platform == "darwin" else nfc_name)).write_text(
        code, encoding="utf-8", newline="\n"
    )

    settings = Settings.load(tmp_path / "data", create=True)
    store = Store(settings.data_dir, backend="sqlite")
    try:
        proj = store.add_project("ev_nfd", repo)
        ingest.index_project(store, proj["id"])
        srcs = store.find("sources", {"project_id": proj["id"], "kind": "code", "is_current": True})
        assert len(srcs) == 1
        src = srcs[0]
        anchor = resolve_symbol_anchor(nfd_name, code, src["metadata"]["analysis"], symbol_name="brew")
        assert anchor is not None

        rec = store.remember(
            proj["id"],
            {
                "kind": "decision",
                "content": "Always return one.",
                "status": "proposed",
                "metadata": {
                    "evidence": "def brew() -> int:",
                },
            },
            [src["id"]],
            symbol_anchor={**anchor, "path": nfd_name},
            comment_anchor={
                "path": nfd_name,
                "tag": "DECISION",
                "line": 2,
                "text_sha256": _text_sha256("Always return one."),
            },
        )

        if sys.platform == "darwin":
            states = evidence.evidence_states(store, proj["id"], [rec], quotes=False)
            assert states[rec["id"]]["evidence_state"] == "anchored"
            assert states[rec["id"]]["symbol_state"] == "unchanged"
            assert states[rec["id"]]["comment_state"] == "present"

        # Cross-platform imported-record NFC fallback even when running on non-darwin.
        with monkeypatch.context() as mp:
            mp.setattr(evidence.sys, "platform", "linux")
            mp.setattr(evidence, "record_is_imported", lambda r, _imp: r["id"] == rec["id"])
            states_imp = evidence.evidence_states(store, proj["id"], [rec], quotes=False)
            assert states_imp[rec["id"]]["evidence_state"] == "anchored"
            assert states_imp[rec["id"]]["symbol_state"] == "unchanged"
            assert states_imp[rec["id"]]["comment_state"] == "present"
    finally:
        store.close()


def test_build_impact_and_doc_mentions_handle_nfd_and_case_diffs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "darwin":
        repo_nfd = tmp_path / "repo_nfd"
        repo_nfd.mkdir()
        _git(repo_nfd, "init")
        _git(repo_nfd, "config", "user.email", "t@e.com")
        _git(repo_nfd, "config", "user.name", "T")
        _git(repo_nfd, "config", "core.precomposeUnicode", "false")

        nfd_name = unicodedata.normalize("NFD", "caf\u00e9.py")
        (repo_nfd / nfd_name).write_text("def espresso_shot() -> int:\n    return 1\n", encoding="utf-8", newline="\n")
        _git(repo_nfd, "add", ".")
        _git(repo_nfd, "commit", "-m", "v1")
        base_sha = _git(repo_nfd, "rev-parse", "HEAD")

        settings = Settings.load(tmp_path / "data_nfd", create=True)
        store = Store(settings.data_dir, backend="sqlite")
        try:
            proj = store.add_project("imp_nfd", repo_nfd)
            ingest.index_project(store, proj["id"])
            src = store.find("sources", {"project_id": proj["id"], "kind": "code", "is_current": True})[0]
            rec = store.remember(
                proj["id"],
                {"kind": "decision", "content": "Espresso returns 1.", "status": "proposed"},
                [src["id"]],
            )
            (repo_nfd / nfd_name).write_text(
                "def espresso_shot() -> int:\n    return 2\n", encoding="utf-8", newline="\n"
            )
            res = impact.build_impact(store, proj["id"], base_sha, worktree=repo_nfd)
            assert any(item["id"] == rec["id"] for item in res["records"])
        finally:
            store.close()

        # Case mismatch under core.ignorecase=true (macOS APFS).
        repo_ci = tmp_path / "repo_ci"
        repo_ci.mkdir()
        _git(repo_ci, "init")
        _git(repo_ci, "config", "user.email", "t@e.com")
        _git(repo_ci, "config", "user.name", "T")
        _git(repo_ci, "config", "core.ignorecase", "true")
        (repo_ci / "foo.py").write_text("def alpha_gate() -> int:\n    return 1\n", encoding="utf-8", newline="\n")
        _git(repo_ci, "add", ".")
        _git(repo_ci, "commit", "-m", "v1")
        ci_sha = _git(repo_ci, "rev-parse", "HEAD")
        os.rename(repo_ci / "foo.py", repo_ci / "Foo.py")
        (repo_ci / "Foo.py").write_text("def alpha_gate() -> int:\n    return 2\n", encoding="utf-8", newline="\n")

        settings_ci = Settings.load(tmp_path / "data_ci", create=True)
        store_ci = Store(settings_ci.data_dir, backend="sqlite")
        try:
            proj_ci = store_ci.add_project("imp_ci", repo_ci)
            ingest.index_project(store_ci, proj_ci["id"])
            src_ci = store_ci.find("sources", {"project_id": proj_ci["id"], "kind": "code", "is_current": True})[0]
            rec_ci = store_ci.remember(
                proj_ci["id"],
                {"kind": "decision", "content": "Alpha returns 1.", "status": "proposed"},
                [src_ci["id"]],
            )
            (repo_ci / "Foo.py").write_text("def alpha_gate() -> int:\n    return 3\n", encoding="utf-8", newline="\n")
            res_ci = impact.build_impact(store_ci, proj_ci["id"], ci_sha, worktree=repo_ci)
            assert any(item["id"] == rec_ci["id"] for item in res_ci["records"])
        finally:
            store_ci.close()

    # Cross-platform unit coverage for impact_docs.documentation_mentions NFD/case matching.
    doc_repo = tmp_path / "doc_repo"
    doc_repo.mkdir()
    _git(doc_repo, "init")
    _git(doc_repo, "config", "user.email", "t@e.com")
    _git(doc_repo, "config", "user.name", "T")
    nfc_doc = unicodedata.normalize("NFC", "README_caf\u00e9.md")
    nfd_doc = unicodedata.normalize("NFD", "README_caf\u00e9.md")
    (doc_repo / nfc_doc).write_text("Uses `compute_ratio` here.\n", encoding="utf-8", newline="\n")
    _git(doc_repo, "add", ".")
    _git(doc_repo, "commit", "-m", "doc")

    with monkeypatch.context() as mp:
        mp.setattr(impact_docs, "is_unicode_insensitive", lambda _p: True)
        mp.setattr(impact_docs, "ignores_case", lambda _p: True)
        mp.setattr(impact_docs, "git_ignore_case", lambda _p, default=False: True)
        out = impact_docs.documentation_mentions(
            doc_repo,
            {nfd_doc.upper(): {"change": "modified"}},
            {"src.py": {"compute_ratio": "modified"}},
        )
        assert out["documents"]
        assert any(d["changed_in_range"] is True for d in out["documents"])


def test_evidence_states_replacement_source_does_not_hijack_nfd_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nfc_name = unicodedata.normalize("NFC", "caf\u00e9.py")
    nfd_name = unicodedata.normalize("NFD", "caf\u00e9.py")
    cafe_code = "def brew() -> int:\n    return 1\n"

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("def other() -> int:\n    return 1\n", encoding="utf-8", newline="\n")
    (repo / nfc_name).write_text(cafe_code, encoding="utf-8", newline="\n")

    settings = Settings.load(tmp_path / "data", create=True)
    store = Store(settings.data_dir, backend="sqlite")
    try:
        proj = store.add_project("ev_multi", repo)
        ingest.index_project(store, proj["id"])
        srcs = store.find("sources", {"project_id": proj["id"], "kind": "code", "is_current": True})
        by_rel = {unicodedata.normalize("NFC", s["metadata"]["relative_path"]): s for s in srcs}
        src_a = by_rel["a.py"]
        src_cafe = by_rel[nfc_name]
        anchor = resolve_symbol_anchor(nfd_name, cafe_code, src_cafe["metadata"]["analysis"], symbol_name="brew")
        assert anchor is not None

        rec = store.remember(
            proj["id"],
            {
                "kind": "decision",
                "content": "Brew returns 1.",
                "status": "proposed",
                "metadata": {"evidence": "def brew() -> int:"},
            },
            [src_a["id"], src_cafe["id"]],
            symbol_anchor={**anchor, "path": nfd_name},
        )

        # Modify a.py and re-index so src_a is replaced while caf\u00e9.py stays unchanged.
        (repo / "a.py").write_text("def other() -> int:\n    return 2\n", encoding="utf-8", newline="\n")
        ingest.index_project(store, proj["id"])

        with monkeypatch.context() as mp:
            mp.setattr(evidence.sys, "platform", "linux")
            mp.setattr(evidence, "record_is_imported", lambda r, _imp: r["id"] == rec["id"])
            states_imp = evidence.evidence_states(store, proj["id"], [rec], quotes=False)
            assert states_imp[rec["id"]]["evidence_state"] == "anchored"
            assert states_imp[rec["id"]]["symbol_state"] == "unchanged"

        with monkeypatch.context() as mp:
            mp.setattr(evidence.sys, "platform", "linux")
            mp.setattr(evidence, "record_is_imported", lambda _r, _imp: False)
            states_native = evidence.evidence_states(store, proj["id"], [rec], quotes=False)
            assert states_native[rec["id"]]["symbol_state"] == "symbol_gone"
    finally:
        store.close()
