"""Release-gate Round 33 regression tests (#790-#792)."""
from __future__ import annotations

import hashlib
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cairnmind.config import Settings
from cairnmind.memory.memory import MemoryManager
from cairnmind.memory.memory_egress import coding_read
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.quote_healing import heal_project_quotes, plan_snapshot_healing
from cairnmind.memory.scope import record_baseline
from cairnmind.memory.sessions import SessionManager
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.service import create_app
from cairnmind.storage.arcade import ArcadeClient
from cairnmind.storage.migration import MigrationRefused, migrate
from cairnmind.storage.sql import utc_now
from cairnmind.store import Store


def _sqlite_store(
    tmp_path: Path,
    name: str = "db",
    *,
    token: str | None = None,
    remote_classes: list[str] | None = None,
) -> Store:
    data_dir = tmp_path / name
    settings = Settings(
        data_dir=data_dir,
        storage_backend="sqlite",
        token=token,
        memory_remote_classes=["project"] if remote_classes is None else list(remote_classes),
    )
    settings.save()
    return Store(data_dir, settings=settings)


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


def _init_git_repo(root: Path, files: dict[str, str]) -> str:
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


def test_arcade_database_name_validation_aligned_across_client_and_migration(tmp_path: Path) -> None:
    """#790: ArcadeClient accepts DATABASE_NAME hyphens and migrate refuses invalid namespaces upfront."""
    store = _sqlite_store(tmp_path)
    try:
        settings = Settings.load(store.data_dir)
    finally:
        store.close()

    client = ArcadeClient(replace(settings, arcade_database="my-db_1"))
    try:
        assert client.database == "my-db_1"
    finally:
        client.close()

    non_ascii_db = "baza_\u0142"
    too_long_db = "a" * 102
    for bad_ns in ("123db", "_foo", non_ascii_db, too_long_db):
        with pytest.raises(ValueError, match="Invalid ArcadeDB database name"):
            ArcadeClient(replace(settings, arcade_database=bad_ns))

        with pytest.raises(MigrationRefused) as exc_info:
            migrate(settings, to="server", target_namespace=bad_ns)
        assert exc_info.value.code == "invalid_namespace"

    bad_cfg_settings = replace(settings, arcade_database="bad-leading_?" )
    with pytest.raises(MigrationRefused) as cfg_exc:
        migrate(bad_cfg_settings, to="server")
    assert cfg_exc.value.code == "invalid_namespace"


def test_plans_next_and_coding_read_withhold_scope_drift_warnings_when_project_held(tmp_path: Path) -> None:
    """#791: POST /plans/next and coding_read('next_task') withhold scope_drift warnings when project is held."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"src/app.py": "A = 1\n", "secret_impl.py": "SECRET = 1\n"})
    store = _sqlite_store(tmp_path, token="test-token", remote_classes=["conversation"])
    try:
        pid = store.add_project("r33-next", repo)["id"]
        c_repo = str(canonical_disk_path(repo))
        with store.write_origin({
            "origin_client": "external",
            "origin_session_id": "ext-r33",
            "origin_evidence": "observed",
            "origin_history": "archived",
        }):
            plan = PlanManager(store).save(
                pid,
                {"title": "Conversation Plan", "goal": "Goal"},
                [{"key": "step-1", "content": "Work on src", "metadata": {"scope": ["src/**"]}}],
                "idem-r33-next",
                worktree=c_repo,
                activate=True,
            )
            step = plan["tasks"][0]
            step_started = store.remember(
                pid,
                {
                    "id": step["id"],
                    "expected_version": step["version"],
                    "expected_plan_version": plan["plan"]["version"],
                    "content": step["content"],
                    "metadata": {**step["metadata"], "state": "in_progress"},
                },
                step["source_ids"],
            )
        record_baseline(store, step_started, c_repo)
        (repo / "secret_impl.py").write_text("SECRET = 2\n", encoding="utf-8", newline="\n")

        sm = SessionManager(store, store.settings)
        hosted_sid = sm.prepare(pid, client="api", worktree=c_repo, held_classes=["project", "third_party"])["session_id"]
        ext_sid = sm.prepare(pid, client="codex", worktree=c_repo)["session_id"]

        app = create_app(store.settings, store=store, start_worker=False)
        headers = {"Authorization": "Bearer test-token"}
        with TestClient(app) as client:
            res_hosted = client.post(
                "/plans/next",
                json={"project": pid, "worktree": c_repo, "session_id": hosted_sid},
                headers=headers,
            )
            assert res_hosted.status_code == 200
            body_hosted = res_hosted.json()
            assert "warnings" not in body_hosted
            assert "secret_impl.py" not in res_hosted.text

            res_ext = client.post(
                "/plans/next",
                json={"project": pid, "worktree": c_repo, "session_id": ext_sid},
                headers=headers,
            )
            assert res_ext.status_code == 200
            body_ext = res_ext.json()
            assert "warnings" in body_ext and "secret_impl.py" in repr(body_ext["warnings"])

            filtered = coding_read("next_task", body_ext, frozenset({"project", "third_party"}), hosted_sid)
            assert "warnings" not in filtered
            assert "secret_impl.py" not in repr(filtered)
    finally:
        store.close()


def test_quote_healing_enforces_uri_schemes_path_ownership_and_bindings(tmp_path: Path) -> None:
    """#792: quote_healing rejects foreign URIs and isolates rootless relative paths across worktrees."""
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    src_repo = tmp_path / "src_repo"
    _init_git_repo(wt1, {"app.py": "VAL = 2\n", "other.py": "OK = 1\n"})
    _init_git_repo(wt2, {"app.py": "VAL = 3\n", "moved.py": "OTHER = 1\n"})
    _init_git_repo(src_repo, {"app.py": "VAL = 1\n"})

    src_store = _sqlite_store(tmp_path, "src_db")
    try:
        src_pid = src_store.add_project("r33-qh-proj", src_repo)["id"]
        s_imp_rel = src_store.snapshot(src_pid, "app.py", "VAL = 1\n", "code", {})
        rec_imp = src_store.remember(
            src_pid,
            {"kind": "fact", "key": "imp-rel", "content": "val is 1", "metadata": {"evidence": "VAL = 1"}},
            [s_imp_rel["id"]],
        )
        exported = MemoryManager(src_store).snapshot(src_pid, worktree=src_repo, profile="full", include_transcripts=True)
    finally:
        src_store.close()

    dst_store = _sqlite_store(tmp_path, "dst_db")
    try:
        imp = MemoryManager(dst_store).import_snapshot(Path(exported["path"]), wt2, heal_quotes=False)
        pid = imp["project"]["id"]
        dst_store.add_project_root(pid, wt1)
        c_wt1 = str(canonical_disk_path(wt1))
        c_wt2 = str(canonical_disk_path(wt2))

        s_https = dst_store.snapshot(
            pid,
            "https://foreign.invalid/repo/app.py",
            "VAL = 1\n",
            "code",
            {"relative_path": "app.py"},
        )
        s_unc = dst_store.snapshot(
            pid,
            "file://foreign-host/share/app.py",
            "VAL = 1\n",
            "code",
            {"relative_path": "app.py"},
        )
        s_other_root = dst_store.snapshot(
            pid,
            (Path(c_wt2) / "app.py").as_uri(),
            "VAL = 1\n",
            "code",
            {"relative_path": "app.py"},
        )
        s_nonimp_rel = dst_store.snapshot(
            pid,
            "app.py",
            "VAL = 1\n",
            "code",
            {"relative_path": "app.py"},
        )
        s_mismatched_root = dst_store.snapshot(
            pid,
            str(Path(c_wt1) / "app.py"),
            "VAL = 1\n",
            "code",
            {"root": c_wt2, "path": str(Path(c_wt1) / "app.py")},
        )
        s_https_with_path = dst_store.snapshot(
            pid,
            "https://foreign.invalid/repo/app.py",
            "VAL_HTTPS_PATH = 1\n",
            "code",
            {"path": "app.py", "relative_path": "app.py"},
        )
        s_rel_mismatch = dst_store.snapshot(
            pid,
            "other.py",
            "VAL_REL_MM = 1\n",
            "code",
            {"root": c_wt1, "relative_path": "app.py"},
        )
        s_uri_other_root_with_path = dst_store.snapshot(
            pid,
            (Path(c_wt2) / "app.py").as_uri(),
            "VAL_URI_OTHER_PATH = 1\n",
            "code",
            {"root": c_wt1, "path": "app.py", "relative_path": "app.py"},
        )
        rec_https = dst_store.remember(
            pid, {"kind": "fact", "key": "q-https", "content": "https ref", "metadata": {"evidence": "VAL = 1"}}, [s_https["id"]]
        )
        rec_unc = dst_store.remember(
            pid, {"kind": "fact", "key": "q-unc", "content": "unc ref", "metadata": {"evidence": "VAL = 1"}}, [s_unc["id"]]
        )
        rec_other = dst_store.remember(
            pid, {"kind": "fact", "key": "q-other", "content": "other root", "metadata": {"evidence": "VAL = 1"}}, [s_other_root["id"]]
        )
        rec_nonimp = dst_store.remember(
            pid, {"kind": "fact", "key": "q-nonimp", "content": "nonimp rootless", "metadata": {"evidence": "VAL = 1"}}, [s_nonimp_rel["id"]]
        )
        rec_mismatch_root = dst_store.remember(
            pid, {"kind": "fact", "key": "q-mmroot", "content": "mismatch root", "metadata": {"evidence": "VAL = 1"}}, [s_mismatched_root["id"]]
        )
        rec_https_path = dst_store.remember(
            pid, {"kind": "fact", "key": "q-https-path", "content": "https with path", "metadata": {"evidence": "VAL_HTTPS_PATH = 1"}}, [s_https_with_path["id"]]
        )
        rec_rel_mismatch = dst_store.remember(
            pid, {"kind": "fact", "key": "q-rel-mm", "content": "rel mismatch", "metadata": {"evidence": "VAL_REL_MM = 1"}}, [s_rel_mismatch["id"]]
        )
        rec_uri_other_with_path = dst_store.remember(
            pid, {"kind": "fact", "key": "q-uri-other-path", "content": "uri other root + path", "metadata": {"evidence": "VAL_URI_OTHER_PATH = 1"}}, [s_uri_other_root_with_path["id"]]
        )

        # Running heal_project_quotes on wt1 must ignore foreign URIs, wt2 paths, mismatches, non-imported rootless, and wt2-bound imports.
        heal_project_quotes(dst_store, pid, worktree=wt1)
        for rec in (rec_https, rec_unc, rec_other, rec_nonimp, rec_imp, rec_mismatch_root, rec_https_path, rec_rel_mismatch, rec_uri_other_with_path):
            loaded = dst_store.client.find_one("records", {"id": rec["id"]}, required=True)
            assert loaded is not None
            assert "quote_ref" not in (loaded.get("metadata") or {})

        # On wt2, the wt2-bound imported record rec_imp is healed/checked, while foreign/non-imported rootless remain untouched.
        heal_project_quotes(dst_store, pid, worktree=wt2)
        imp_after = dst_store.client.find_one("records", {"id": rec_imp["id"]}, required=True)
        assert imp_after is not None
        assert (imp_after.get("metadata") or {}).get("quote_ref", {}).get("status") in {"stale_ref", "validation_failed"}
        for rec in (rec_https, rec_unc, rec_nonimp, rec_mismatch_root, rec_https_path, rec_rel_mismatch, rec_uri_other_with_path):
            loaded = dst_store.client.find_one("records", {"id": rec["id"]}, required=True)
            assert loaded is not None
            assert "quote_ref" not in (loaded.get("metadata") or {})

        # Snapshot healing also refuses foreign URIs and out-of-origin paths carrying relative_path.
        fake_payload = {
            "sources": [
                {
                    "id": "s-https",
                    "project_id": pid,
                    "kind": "code",
                    "uri": "https://foreign.invalid/repo/app.py",
                    "sha256": hashlib.sha256(b"VAL = 1\n").hexdigest(),
                    "content": "VAL = 1\n",
                    "created_at": utc_now(),
                    "metadata": {"relative_path": "app.py"},
                },
                {
                    "id": "s-foreign-path",
                    "project_id": pid,
                    "kind": "code",
                    "uri": str(Path("/other_origin/app.py")),
                    "sha256": hashlib.sha256(b"VAL = 1\n").hexdigest(),
                    "content": "VAL = 1\n",
                    "created_at": utc_now(),
                    "metadata": {"path": "/other_origin/app.py", "relative_path": "app.py"},
                },
                {
                    "id": "s-foreign-uri-local-path",
                    "project_id": pid,
                    "kind": "code",
                    "uri": "file:///other_origin/app.py",
                    "sha256": hashlib.sha256(b"VAL = 1\n").hexdigest(),
                    "content": "VAL = 1\n",
                    "created_at": utc_now(),
                    "metadata": {"path": "app.py", "relative_path": "app.py"},
                },
            ],
            "records": [
                {
                    "id": "r-https",
                    "project_id": pid,
                    "kind": "fact",
                    "key": "k1",
                    "content": "c1",
                    "source_ids": ["s-https"],
                    "status": "proposed",
                    "version": 1,
                    "metadata": {"evidence": "VAL = 1"},
                },
                {
                    "id": "r-foreign-path",
                    "project_id": pid,
                    "kind": "fact",
                    "key": "k2",
                    "content": "c2",
                    "source_ids": ["s-foreign-path"],
                    "status": "proposed",
                    "version": 1,
                    "metadata": {"evidence": "VAL = 1"},
                },
                {
                    "id": "r-foreign-uri-local-path",
                    "project_id": pid,
                    "kind": "fact",
                    "key": "k3",
                    "content": "c3",
                    "source_ids": ["s-foreign-uri-local-path"],
                    "status": "proposed",
                    "version": 1,
                    "metadata": {"evidence": "VAL = 1"},
                },
            ],
        }
        snap_plan = plan_snapshot_healing(fake_payload, wt1, origin_root=c_wt1)
        assert snap_plan.actions == []
    finally:
        dst_store.close()
