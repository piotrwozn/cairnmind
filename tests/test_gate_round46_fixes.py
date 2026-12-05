"""Release-gate Round 46 regression tests (#831)."""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from uuid import uuid4

from cairnmind.config import Settings
from cairnmind.memory import memory as portable
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.quote_healing import (
    heal_project_quotes,
    heal_snapshot_package,
    locate_and_validate_quote,
    sha256_quote,
)
from cairnmind.memory.quote_healing_apply import _restored_match_outcome
from cairnmind.memory.quote_healing_locate import _adjacent_lines, _context_lines
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.ingest import index_project
from cairnmind.storage.sql import utc_now
from cairnmind.store import Store


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_repo(root: Path, files: dict[str, str]) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Tester")
    _git(root, "config", "user.email", "tester@example.invalid")
    for rel, text in files.items():
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return _git(root, "rev-parse", "HEAD")


def _sqlite_store(tmp_path: Path, name: str = "db") -> Store:
    data_dir = tmp_path / name
    settings = Settings(data_dir=data_dir, storage_backend="sqlite")
    settings.save()
    return Store(data_dir, settings=settings)


def _write_unhydrated_snapshot(root: Path, project_id: str, commit_sha: str) -> Path:
    now = utc_now()
    abs_path = str(canonical_disk_path(root) / "app.py")
    src_id = str(uuid4())
    rec_id = str(uuid4())
    body_v1 = "line1 = 1\nline2 = 2\nline3 = 3\n"
    body_sha = hashlib.sha256(body_v1.encode("utf-8")).hexdigest()
    source = {
        "id": src_id,
        "project_id": project_id,
        "uri": abs_path,
        "kind": "code",
        "content": "",
        "sha256": body_sha,
        "content_sha256": body_sha,
        "evidence_type": "git_ref",
        "file_path": "app.py",
        "commit_sha": commit_sha,
        "line_start": 1,
        "line_end": 3,
        "metadata": {
            "path": abs_path,
            "root": str(canonical_disk_path(root)),
            "relative_path": "app.py",
            "git_commit": commit_sha,
        },
        "is_current": True,
        "created_at": now,
    }
    record = {
        "id": rec_id,
        "project_id": project_id,
        "kind": "fact",
        "key": "unhydrated.line",
        "version": 1,
        "supersedes": None,
        "status": "proposed",
        "content": "line2 equals 2",
        "source_ids": [src_id],
        "metadata": {
            "evidence": "line2 = 2",
            "quote_ref": {
                "source_id": src_id,
                "path": "app.py",
                "commit_sha": commit_sha,
                "line_start": 5,
                "line_end": 5,
                "quote_sha256": sha256_quote("line2 = 2"),
                "status": "healed",
                "ref_status": "valid",
            },
        },
        "created_at": now,
        "updated_at": now,
    }
    rec_node = {
        "id": f"record:{rec_id}",
        "project_id": project_id,
        "kind": "fact",
        "label": record["content"],
        "source_id": src_id,
        "metadata": {**record["metadata"], "record_id": rec_id, "status": "proposed"},
    }
    src_node = {
        "id": f"source:{src_id}",
        "project_id": project_id,
        "kind": "source",
        "label": abs_path,
        "source_id": src_id,
        "metadata": {"source_id": src_id, "source_kind": "code"},
    }
    edge = {
        "id": hashlib.sha256(f"record:{rec_id}\0supported_by\0source:{src_id}".encode()).hexdigest(),
        "project_id": project_id,
        "from_id": f"record:{rec_id}",
        "to_id": f"source:{src_id}",
        "kind": "supported_by",
        "source_id": src_id,
        "status": "observed",
    }
    payload: dict[str, list[dict]] = {table: [] for table in portable.TABLES}
    payload["sources"] = [source]
    payload["records"] = [record]
    payload["record_revisions"] = [
        {"id": f"{rec_id}:1", "project_id": project_id, "record_id": rec_id,
         "version": 1, "snapshot": record, "recorded_at": now}
    ]
    payload["nodes"] = [rec_node, src_node]
    payload["edges"] = [edge]
    for table in payload:
        payload[table].sort(key=lambda r: r["id"])
    objects = portable._descriptors(payload)
    folder = root / ".memory" / "cairnmind"
    for table, rows in payload.items():
        for desc, row in zip(objects[table], rows, strict=True):
            portable._write_whole(folder / desc["path"], portable._bytes(row))
    manifest = {
        "format": portable.FORMAT,
        "format_version": portable.VERSION,
        "project": {"id": project_id, "name": "proj"},
        "origin_root": str(root.resolve()),
        "root_aliases": [str(root.resolve())],
        "active_plan_id": None,
        "counts": {table: len(payload[table]) for table in portable.TABLES},
        "state_hash": portable._state_hash(payload),
        "processing": {},
        "completeness": {"meaning": "committed_rows_only", "models_required": False},
        "objects": objects,
        "created_at": now,
        "parent_id": None,
        "ancestors": [],
        "content_hash": "0" * 64,
    }
    manifest["snapshot_id"] = portable._manifest_id(manifest)
    raw = portable._bytes(manifest)
    portable._atomic_write(folder / "manifests" / f"{manifest['snapshot_id']}.json", raw)
    manifest_path = folder / "manifest.json"
    portable._atomic_write(manifest_path, raw)
    return manifest_path


def test_context_and_adjacent_lines_handle_oob_zero_and_negative_indices() -> None:
    lines = ["a = 1", "b = 2", "c = 3"]
    assert _context_lines(lines, 999, 999) == ([], [])
    assert _context_lines(lines, 1, -99) == ([], [])
    assert _context_lines(lines, 0, 0) == ([], ["a = 1", "b = 2", "c = 3"])

    assert _adjacent_lines(lines, 999, 999) == (None, None)
    assert _adjacent_lines(lines, 1, -99) == (None, None)
    assert _adjacent_lines(lines, 1, -1) == (None, None)
    assert _adjacent_lines(lines, 1, 0) == (None, None)
    assert _adjacent_lines(lines, 1, 1) == (None, "b = 2")
    assert _adjacent_lines(lines, 2, 2) == ("a = 1", "c = 3")


def test_locate_and_validate_quote_normalizes_invalid_and_ungrounded_bounds() -> None:
    old_code = "a = 1\nb = 2\nc = 3\n"
    new_code = "header = 0\na = 1\nb = 2\nc = 3\n"
    quote = "b = 2"

    for bad_start, bad_end in (
        (999, 999),
        (2, 1),
        (1, 999),
        (1, 1),
        (True, True),
        (-5, -5),
    ):
        outcome = locate_and_validate_quote(
            old_content=old_code,
            new_content=new_code,
            quote_text=quote,
            old_line_start=bad_start,  # type: ignore[arg-type]
            old_line_end=bad_end,  # type: ignore[arg-type]
            old_path="app.py",
            new_path="app.py",
            old_commit_sha="c1",
            new_commit_sha="c2",
        )
        assert outcome.status == "healed"
        assert outcome.new_line_start == 3
        assert outcome.new_line_end == 3

    dup_old = "x = 1\ny = 2\nx = 1\n"
    dup_new = "header = 0\n" + dup_old
    dup_outcome = locate_and_validate_quote(
        old_content=dup_old,
        new_content=dup_new,
        quote_text="x = 1",
        old_line_start=999,
        old_line_end=999,
        old_path="dup.py",
        new_path="dup.py",
        old_commit_sha="c1",
        new_commit_sha="c2",
    )
    assert dup_outcome.status == "ambiguous_context"

    empty_outcome = locate_and_validate_quote(
        old_content="",
        new_content=new_code,
        quote_text=quote,
        old_line_start=5,
        old_line_end=5,
        old_path="app.py",
        new_path="app.py",
        old_commit_sha="c1",
        new_commit_sha="c2",
    )
    assert empty_outcome.status == "stale_ref"
    assert empty_outcome.strategy == "ungrounded_original_quote"


def test_heal_project_and_snapshot_tolerate_oob_evidence_lines_and_unhydrated_git_ref(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, {"app.py": "line1 = 1\nline2 = 2\nline3 = 3\n"})
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("proj", repo)
        pid = proj["id"]
        index_project(store, pid)
        src = store.find("sources", {"project_id": pid, "is_current": True})[0]

        rec = store.remember(
            pid,
            {
                "kind": "fact",
                "key": "app.line2",
                "content": "line2 equals 2",
                "metadata": {"evidence": "line2 = 2", "evidence_lines": [999, 999]},
            },
            [src["id"]],
        )
        assert rec["metadata"]["evidence_lines"] == [999, 999]

        (repo / "app.py").write_text("header = 0\nline1 = 1\nline2 = 2\nline3 = 3\n", encoding="utf-8", newline="\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "shift lines")

        res = heal_project_quotes(store, pid, repo, dry_run=True)
        assert res["status"] == "preview"
        assert len(res["healed"]) == 1
        assert res["healed"][0]["record_id"] == rec["id"]
        assert res["healed"][0]["new_lines"] == [3, 3]

        snap = MemoryManager(store).snapshot(pid)
        pkg_res = heal_snapshot_package(snap["path"], repo, dry_run=True)
        assert pkg_res["status"] == "preview"
        assert len(pkg_res["healed"]) == 1

        # Unhydrated git_ref source (content="", unresolvable commit) with quote_ref line_start=5 must not crash.
        repo2 = tmp_path / "repo2"
        _init_repo(repo2, {"app.py": "line1 = 1\nline2 = 2\nline3 = 3\n"})
        (repo2 / "app.py").write_text("header = 0\nline1 = 1\nline2 = 2\nline3 = 3\n", encoding="utf-8", newline="\n")
        _git(repo2, "add", ".")
        _git(repo2, "commit", "-qm", "shift lines")
        c2_v2 = _git(repo2, "rev-parse", "HEAD")
        manifest_path = _write_unhydrated_snapshot(repo2, str(uuid4()), "0" * 40)
        res_unhydrated = heal_snapshot_package(manifest_path, repo2, target_commit=c2_v2, dry_run=True)
        assert len(res_unhydrated["stale_ref"]) == 1
        assert res_unhydrated["stale_ref"][0]["strategy"] == "ungrounded_original_quote"
    finally:
        store.close()


def test_restored_match_outcome_handles_oob_and_bool_bounds() -> None:
    new_content = "alpha = 1\nbeta = 2\n"
    for bad_start, bad_end in ((999, 999), (True, True), (2, 1)):
        outcome = _restored_match_outcome(
            new_content=new_content,
            quote_text="beta = 2",
            old_start=bad_start,  # type: ignore[arg-type]
            old_end=bad_end,  # type: ignore[arg-type]
            old_path="x.py",
            new_path="x.py",
            old_commit="c1",
            target_sha="c2",
        )
        assert outcome is not None
        assert outcome.status == "healed"
        assert outcome.new_line_start == 2
        assert outcome.new_line_end == 2
