"""Release-gate Round 48 regression tests (#833)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from conftest import as_person, person_proven

from cairnmind.agents.extraction_input import source_text
from cairnmind.config import Settings
from cairnmind.memory import code_decisions, conflicts, impact_verdicts, memory_acts, record_replace
from cairnmind.memory.confirmation import person_source
from cairnmind.memory.impact import build_impact
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.secret_mask import MASK, indexed_note_metadata
from cairnmind.memory.verification import _output_source, run_check
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.ingest import index_pending_sources
from cairnmind.store import Store
from cairnmind.terminal.inspector import Inspector

SECRET_TOKEN = "ghp_" + "R48TestToken0123456789AbCdEfGhIjKlMn"


def _sqlite_store(tmp_path: Path, name: str = "db") -> Store:
    data_dir = tmp_path / name
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    return Store(data_dir, settings=settings)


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


def _assert_masked_in_chunks(store: Store, source_id: str, secret: str) -> dict:
    src = store.find("sources", {"id": source_id})[0]
    meta = src.get("metadata") or {}
    assert meta.get("masked") is True
    assert MASK in source_text(src)
    assert secret not in source_text(src)
    chunks = store.find("chunks", {"source_id": source_id})
    assert chunks, f"Expected indexed chunks for {src['uri']}"
    assert all(secret not in chunk["text"] for chunk in chunks)
    assert any(MASK in chunk["text"] for chunk in chunks)
    return src


def test_plan_save_masks_registered_and_known_secrets_before_chunking(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("proj", repo)
        pid = proj["id"]
        service_token = store.settings.token
        assert len(service_token) >= 12

        mgr = PlanManager(store)
        saved_secret = mgr.save(
            pid,
            {"title": "Deploy", "goal": f"Authenticate with {service_token}", "constraints": []},
            [{"key": "step-1", "content": f"Verify token {SECRET_TOKEN} works"}],
            idempotency_key="plan-secret-1",
        )
        mgr.save(
            pid,
            {"title": "Clean plan", "goal": "No secret here", "constraints": []},
            [{"key": "clean-step", "content": "Run unit tests cleanly"}],
            idempotency_key="plan-clean-1",
        )

        index_pending_sources(store)

        plan_id = saved_secret["plan"]["id"]
        secret_src = store.find("sources", {"project_id": pid, "uri": f"plan://{plan_id}"})[0]
        _assert_masked_in_chunks(store, secret_src["id"], service_token)
        _assert_masked_in_chunks(store, secret_src["id"], SECRET_TOKEN)

        clean_srcs = [s for s in store.find("sources", {"project_id": pid, "kind": "plan"}) if s["id"] != secret_src["id"]]
        assert len(clean_srcs) == 1
        assert not (clean_srcs[0].get("metadata") or {}).get("masked")
    finally:
        store.close()


def test_review_conflict_replace_and_confirm_plan_mask_audit_reasons(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("proj", repo)
        pid = proj["id"]
        svc_token = store.settings.token

        s0 = store.snapshot(pid, "transcript://seed/0", "Seed finding A", "transcript")
        s1 = store.snapshot(pid, "transcript://seed/1", "Seed finding B", "transcript")
        rec_a = store.remember(pid, {"kind": "decision", "key": "rec.a", "content": "Decision A"}, [s0["id"]])
        rec_b = store.remember(
            pid,
            {
                "kind": "decision",
                "key": "rec.b",
                "content": "Decision B",
                "metadata": {"possible_conflicts": [rec_a["id"]]},
            },
            [s1["id"]],
        )
        as_person_rec = as_person(store, pid, {"kind": "fact", "key": "rec.p", "content": "Fact P"}, [s0["id"]])

        inspector = Inspector(store)
        with person_proven():
            rev = inspector.review(pid, rec_a["id"], "confirm", expected_version=1, reason=f"token={svc_token}")
            conf = conflicts.resolve_conflict(
                store, pid, rec_b["id"], rec_a["id"], "different_scopes", 1, 2, reason=f"key={SECRET_TOKEN}"
            )
            rep = record_replace.replace_record(
                store, pid, as_person_rec["id"], "Fact P updated", 1, reason=f"secret={svc_token}"
            )
            saved_plan = PlanManager(store).save(
                pid,
                {"title": "Plan P", "goal": "Ship", "constraints": []},
                [{"key": "s1", "content": "Do s1"}],
                idempotency_key="plan-confirm-1",
            )
            plan = saved_plan["plan"]
            cplan = memory_acts.confirm_plan(store, pid, plan["id"], plan["version"], reason=f"secret={SECRET_TOKEN}")

        index_pending_sources(store)

        _assert_masked_in_chunks(store, rev["audit_source_id"], svc_token)
        _assert_masked_in_chunks(store, conf["audit_source_id"], SECRET_TOKEN)
        _assert_masked_in_chunks(store, rep["audit_source_id"], svc_token)
        _assert_masked_in_chunks(store, cplan["audit_source_id"], SECRET_TOKEN)
    finally:
        store.close()


def test_git_trailer_and_person_source_mask_secrets(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, {"app.py": "X = 1\n"})
    (repo / "app.py").write_text("X = 2\n", encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(
        repo,
        "commit",
        "-qm",
        f"Add token rule\n\nDecision: Never commit {SECRET_TOKEN} in code",
    )

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("proj", repo)
        pid = proj["id"]

        res = code_decisions._ingest_trailers(store, pid, [canonical_disk_path(repo)])
        assert res["created"] == 1
        index_pending_sources(store)

        trailer_src = next(
            s for s in store.find("sources", {"project_id": pid}) if (s.get("metadata") or {}).get("origin") == "git_trailer"
        )
        _assert_masked_in_chunks(store, trailer_src["id"], SECRET_TOKEN)

        psrc = person_source(
            store,
            pid,
            "confirmed",
            context={"actor_name": "Ada", "branch": f"feat-{SECRET_TOKEN}", "commit": "a" * 40},
        )
        index_pending_sources(store)
        _assert_masked_in_chunks(store, psrc["id"], SECRET_TOKEN)
    finally:
        store.close()


def test_check_output_and_check_profile_use_indexed_text_without_chunking(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, {"app.py": "X = 1\n"})
    (repo / ".cairnmind").mkdir(parents=True, exist_ok=True)
    checks_toml = (
        '[checks.unit]\n'
        f'argv = ["python3", "-c", "print(\'{SECRET_TOKEN}\')"]\n'
    )
    (repo / ".cairnmind" / "checks.toml").write_text(checks_toml, encoding="utf-8", newline="\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "add check")

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("proj", repo)
        pid = proj["id"]
        saved_plan = PlanManager(store).save(
            pid,
            {"title": "Check plan", "goal": "Verify", "constraints": []},
            [{"key": "task-1", "content": "Run unit check", "metadata": {"required_profiles": ["unit"]}}],
            idempotency_key="plan-check-1",
        )
        task = saved_plan["tasks"][0]

        run = run_check(store, store.settings, pid, "unit", task["id"], repo)
        assert run["passed"] is True
        index_pending_sources(store)

        out_src = store.find("sources", {"id": run["source_ids"]["stdout"]})[0]
        out_meta = out_src.get("metadata") or {}
        assert out_meta.get("masked") is True
        assert "normalized_text" not in out_meta
        assert "indexed_text" in out_meta
        assert MASK in source_text(out_src)
        assert SECRET_TOKEN not in source_text(out_src)
        assert store.find("chunks", {"source_id": out_src["id"]}) == []

        prof_src = store.find("sources", {"id": run["profile_source_id"]})[0]
        prof_meta = prof_src.get("metadata") or {}
        assert prof_meta.get("masked") is True
        assert "normalized_text" not in prof_meta
        assert SECRET_TOKEN not in source_text(prof_src)
        assert store.find("chunks", {"source_id": prof_src["id"]}) == []

        # Direct unit checks for indexed_note_metadata & _output_source recover path
        clean_meta = indexed_note_metadata(store.settings, "clean stdout", {"run_id": "r0"})
        assert clean_meta == {"run_id": "r0"}
        out_id, _ = _output_source(store, pid, "r1", "stderr", f"err {store.settings.token}".encode(), 4096)
        err_src = store.find("sources", {"id": out_id})[0]
        assert err_src["metadata"]["masked"] is True
        assert store.settings.token not in source_text(err_src)
    finally:
        store.close()


def test_impact_verdict_note_uses_indexed_text_without_chunking(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    base = _init_repo(repo, {"app.py": "VALUE = 1\n"})
    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("proj", repo)
        pid = proj["id"]
        src_path = canonical_disk_path(repo) / "app.py"
        src = store.snapshot(
            pid,
            src_path.as_uri(),
            "VALUE = 1\n",
            "code",
            metadata={"path": str(src_path), "root": str(canonical_disk_path(repo)), "relative_path": "app.py"},
        )
        rec = store.remember(
            pid,
            {"kind": "fact", "key": "app.val", "content": "Value is 1", "metadata": {"evidence": "VALUE = 1"}},
            [src["id"]],
        )
        (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8", newline="\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "change value")

        report = build_impact(store, pid, base, repo)
        entry = next(r for r in report["records"] if r["id"] == rec["id"])

        with person_proven():
            saved = impact_verdicts.record_verdict(
                store,
                pid,
                rec["id"],
                entry["fingerprint"],
                "needs_update",
                base,
                repo,
                note=f"Update secret {SECRET_TOKEN}",
            )
        index_pending_sources(store)

        v_src = store.find("sources", {"id": saved["audit_source_id"]})[0]
        v_meta = v_src.get("metadata") or {}
        assert v_meta.get("masked") is True
        assert "normalized_text" not in v_meta
        assert "indexed_text" in v_meta
        assert MASK in source_text(v_src)
        assert SECRET_TOKEN not in source_text(v_src)
        assert store.find("chunks", {"source_id": v_src["id"]}) == []
    finally:
        store.close()
