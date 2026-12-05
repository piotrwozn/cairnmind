"""Release-gate Round 15 regression tests (#738-#740)."""
from __future__ import annotations

import gc
import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import own_module
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cairnmind.agents.retrieval import Retriever
from cairnmind.agents.vcr import VcrOllama, normalize_for_key, request_key
from cairnmind.config import Settings
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.verification import run_check
from cairnmind.scip.definitions import rank_definitions
from cairnmind.scip.ingest import index_project
from cairnmind.storage import store_writer
from cairnmind.storage.arcade import ArcadeError
from cairnmind.storage.arcade_backend import ArcadeBackend
from cairnmind.storage.storage_query import db_update_where
from cairnmind.storage.store_readonly import ReadOnlyStoreError
from cairnmind.storage.store_writer import StoreWriterLost, take_over_at
from cairnmind.store import Store
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.live_adapter import LiveUiAdapter
from cairnmind.ui.schemas import CreateFactRequest
from cairnmind.ui.server import attach_ui_routes


def _init_repo(root: Path, files: dict[str, str], *, name: str = "repo") -> tuple[Path, str]:
    repo = root / name
    repo.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    env_git = [
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@localhost",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run(["git", "-C", str(repo), "init", "--quiet"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), *env_git, "commit", "--quiet", "-m", "init"], check=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return repo, head.stdout.strip()


# ---------------------------------------------------------------------------
# #738: Fenced wipe_all_collections, ReadOnlyClient SQLite, inspect() cleanup, Settings.load
# ---------------------------------------------------------------------------


def test_wipe_all_collections_verifies_writer_inside_transaction_for_sqlite_and_arcade(tmp_path: Path) -> None:
    shared_db = tmp_path / "shared-wipe.db"
    inst1_dir = tmp_path / "inst1"
    inst2_dir = tmp_path / "inst2"
    repo, _ = _init_repo(tmp_path, {"a.py": "VAL = 1\n"}, name="repo_wipe")

    cfg1 = Settings(data_dir=inst1_dir, storage_backend="sqlite", db_path=str(shared_db), token="t1")
    cfg1.save()
    s1 = Store(inst1_dir, settings=cfg1)
    try:
        proj = s1.add_project("wipe-proj", repo)
        s1.snapshot(proj["id"], "manual://wipe", "Must survive lost-writer wipe", kind="manual")

        # Simulate takeover occurring AFTER require_writer(s1) pre-check passes, right before DELETE in tx.
        orig_raw_tx = s1.backend.raw_transaction
        flipped = {"done": False}

        def racing_raw_tx(*args, **kwargs):
            if not flipped["done"]:
                flipped["done"] = True
                assert take_over_at(inst2_dir, backend="sqlite", db_path=str(shared_db))["taken_over"] is True
            return orig_raw_tx(*args, **kwargs)

        s1.backend.raw_transaction = racing_raw_tx  # type: ignore[method-assign]
        try:
            with pytest.raises(StoreWriterLost):
                s1.backend.wipe_all_collections(("sources", "records"))
        finally:
            s1.backend.raw_transaction = orig_raw_tx  # type: ignore[method-assign]

        # Re-open via inst2 (current writer) and verify project + snapshot rows survived intact.
        cfg2 = Settings.load(inst2_dir, create=False, backend="sqlite", db_path=str(shared_db))
        s2 = Store(inst2_dir, settings=cfg2)
        try:
            assert len(s2.list_projects()) == 1
            assert len(s2.find("sources", {"project_id": proj["id"]})) >= 1
        finally:
            s2.close()

        # Verify ArcadeBackend.wipe_all_collections enforces verify_wipe_writer_in_tx + 503 ConcurrentModification mapping.
        from contextlib import contextmanager

        other_row = {"name": "writer", "installation_id": "other-inst-id", "host": "other"}
        events: list[str] = []

        class FakeTx:
            def find_one(self, collection: str, where=(), *, columns=None, order_by=(), required=False):
                if collection == "journal_state":
                    return {"id": "current", "writer": "other-inst-id"}
                if collection == "devbrain_meta":
                    return other_row
                return None

            def query(self, sql: str, params=None):
                if "journal_state" in sql:
                    return [{"writer": "other-inst-id"}]
                if "devbrain_meta" in sql:
                    return [other_row]
                return []

            def command(self, sql: str, params=None):
                events.append(sql)
                return []

        class FakeArcadeClient:
            def __init__(self, *, concurrent_conflict: bool = False) -> None:
                self.concurrent_conflict = concurrent_conflict

            def query(self, sql: str, params=None):
                if "schema:types" in sql:
                    return [{"name": "devbrain_meta"}, {"name": "journal_state"}, {"name": "sources"}]
                # Outside tx (before takeover): still shows s1 as writer
                if "devbrain_meta" in sql:
                    return [{"name": "writer", "installation_id": s1.installation.id, "host": "here"}]
                if "journal_state" in sql:
                    return [{"writer": s1.installation.id}]
                return []

            @contextmanager
            def transaction(self, *args, **kwargs):
                if self.concurrent_conflict:
                    # Simulate takeover visible after commit MVCC 503 conflict
                    self.concurrent_conflict = False
                    raise ArcadeError("conflict", status_code=503, exception_name="ConcurrentModificationException")
                yield FakeTx()

        class FakeStore:
            def __init__(self, client) -> None:
                self.client = client
                self.installation = s1.installation
                self._writer_lost = None
                self.not_writer = None
                self.read_only = False
                self._lock_held = False

            @contextmanager
            def hold_writer_lock(self):
                self._lock_held = True
                try:
                    yield
                finally:
                    self._lock_held = False

        fake_store = FakeStore(FakeArcadeClient())
        backend_a = ArcadeBackend(fake_store)
        with pytest.raises(StoreWriterLost):
            backend_a.wipe_all_collections(("sources",))
        assert events == []
        assert not fake_store._lock_held

        # Also verify 503 ConcurrentModification after pre-check queries live fence and maps to StoreWriterLost.
        class ConflictAfterPrecheckClient(FakeArcadeClient):
            def __init__(self) -> None:
                super().__init__(concurrent_conflict=True)
                self._queries = 0

            def query(self, sql: str, params=None):
                self._queries += 1
                if self._queries >= 5 and "devbrain_meta" in sql:
                    return [other_row]
                return super().query(sql, params)

        conflict_store = FakeStore(ConflictAfterPrecheckClient())
        with pytest.raises(StoreWriterLost):
            ArcadeBackend(conflict_store).wipe_all_collections(("sources",))
    finally:
        s1.close()


def test_sqlite_readonly_client_inspect_cleanup_and_settings_load_overrides(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CAIRNMIND_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("CAIRNMIND_DB_PATH", raising=False)

    data_dir = tmp_path / "data"
    repo, _ = _init_repo(tmp_path, {"m.py": "M = 1\n"}, name="repo_ro")
    cfg = Settings(data_dir=data_dir, storage_backend="sqlite", token="tok")
    cfg.save()
    store = Store(data_dir, settings=cfg)
    try:
        proj = store.add_project("ro-proj", repo)
        assert len(store.find("projects", {"id": proj["id"]})) == 1
    finally:
        store.close()

    # 1. Store.open_readonly wraps SQLite client proxy in ReadOnlyClient so even empty-match writes raise ReadOnlyStoreError.
    ro = Store.open_readonly(cfg)
    try:
        with pytest.raises(ReadOnlyStoreError):
            ro.client.update_where("projects", set_fields={"name": "tamper"}, where={"id": "nonexistent"})
        with pytest.raises(ReadOnlyStoreError):
            ro.client.delete_where("projects", where={"id": "nonexistent"}, limit=0)
    finally:
        ro.close()

    # 2. store_writer.inspect closes Store.open_readonly connections even with cyclic GC disabled.
    open_conns: list[sqlite3.Connection] = []
    orig_connect = sqlite3.connect

    def tracked_connect(*args, **kwargs):
        conn = orig_connect(*args, **kwargs)
        open_conns.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracked_connect)
    was_gc = gc.isenabled()
    gc.disable()
    try:
        info = store_writer.inspect(cfg)
        assert info["role"] == "writer"
        assert open_conns
        for conn in open_conns:
            with pytest.raises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")
    finally:
        if was_gc:
            gc.enable()

    # 3. Settings.load(create=False, backend=..., db_path=...) applies explicit overrides instead of dropping them.
    override_db = tmp_path / "override.db"
    loaded = Settings.load(data_dir, create=False, backend="sqlite", db_path=f"  {override_db}  ")
    assert loaded.storage_backend == "sqlite"
    assert loaded.db_path == str(override_db)


# ---------------------------------------------------------------------------
# #739: UI multi-worktree file_context, _project_plans, ask, clone_version, STALE_CODE gate
# ---------------------------------------------------------------------------


def test_live_ui_secondary_worktree_parity_and_stale_code_gate(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CAIRNMIND_STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("CAIRNMIND_KNOWLEDGE_AGENT", "disabled")
    primary, _ = _init_repo(
        tmp_path,
        {
            "shared.py": "WORKTREE = 'primary'\nSECRET_MARK = 'prim'\n",
            "app.py": "def run_task():\n    return 1\n",
        },
        name="ui_primary",
    )
    secondary, _ = _init_repo(
        tmp_path,
        {
            "shared.py": "WORKTREE = 'secondary'\nBRANCH_ONLY_FACT = 'sec'\n",
            "secondary_only.py": "SEC_CONST = 42\n",
        },
        name="ui_secondary",
    )
    (secondary / "plan_linked.py").write_text("LINKED_IN_SEC = True\n", encoding="utf-8", newline="\n")

    cfg = Settings(data_dir=tmp_path / "ui-data", storage_backend="sqlite", token="ui-tok")
    cfg.save()
    store = Store(cfg.data_dir, settings=cfg)
    try:
        proj = store.add_project("multi-ui", primary)
        pid = proj["id"]
        store.add_project_root(pid, secondary)

        bus = UiEventBus()
        adapter = LiveUiAdapter(store, cfg, bus)

        # Create fact targeting a secondary-only file and another targeting a disambiguated secondary path.
        sec_fact = adapter.create_fact(
            CreateFactRequest(
                kind="fact",
                key="sec-only",
                title="Secondary only",
                content="SEC_CONST is 42",
                source_path="secondary_only.py",
                line_start=1,
                line_end=1,
                verbatim_quote="SEC_CONST = 42",
            ),
            pid,
        )["claim"]

        # Create fact pinned explicitly to secondary shared.py (different from primary/shared.py).
        sec_shared_rec = adapter.create_fact(
            CreateFactRequest(
                kind="fact",
                key="sec-shared",
                title="Shared in secondary",
                content="Secondary shared branch fact",
                source_path="shared.py",
                line_start=1,
                line_end=2,
                verbatim_quote="BRANCH_ONLY_FACT = 'sec'",
            ),
            pid,
            preferred_root=str(secondary),
        )["claim"]

        # Secondary-only file_context works via direct call and FastAPI route; claimId disambiguates shared.py.
        ctx_sec_only = adapter.file_context("secondary_only.py", 1, 10, pid)
        assert "SEC_CONST = 42" in "\n".join(line["text"] for line in ctx_sec_only["lines"])

        ctx_shared_sec = adapter.file_context("shared.py", 1, 10, pid, claim_id=sec_shared_rec["id"])
        assert ctx_shared_sec["current_disk_sha256"] == hashlib.sha256((secondary / "shared.py").read_bytes()).hexdigest()
        assert "WORKTREE = 'secondary'" in ctx_shared_sec["lines"][0]["text"]

        # Without claim_id, shared.py defaults to primary.
        ctx_shared_prim = adapter.file_context("shared.py", 1, 10, pid)
        assert ctx_shared_prim["current_disk_sha256"] == hashlib.sha256((primary / "shared.py").read_bytes()).hexdigest()

        # Verify FastAPI route forwards claimId cleanly.
        app = FastAPI()
        attach_ui_routes(app, store, cfg, bus=bus)
        client = TestClient(app)
        res = client.get(f"/api/ui/file-context?path=shared.py&lineStart=1&lineEnd=5&project={pid}&claimId={sec_shared_rec['id']}")
        assert res.status_code == 200
        assert res.json()["current_disk_sha256"] == ctx_shared_sec["current_disk_sha256"]

        # Verify _project_plans computes file_fingerprints for secondary-only linked_files and task scope paths.
        saved_plan = PlanManager(store).save(
            pid,
            {"title": "Multi-root plan", "goal": "Hash secondary files", "constraints": []},
            [{"key": "step-1", "content": "Verify task gate", "metadata": {"scope": ["secondary_only.py"]}}],
            idempotency_key="multi-root-plan",
            activate=True,
        )
        plan_meta = dict(saved_plan["plan"].get("metadata") or {})
        plan_meta["linked_files"] = ["plan_linked.py"]
        db_update_where(store, "plans", set_fields={"metadata": plan_meta}, where={"id": saved_plan["plan"]["id"]})
        snap = adapter.snapshot(pid)
        plan_dto = snap["plans"][0]
        assert plan_dto["file_fingerprints"]["plan_linked.py"] == hashlib.sha256((secondary / "plan_linked.py").read_bytes()).hexdigest()
        assert plan_dto["file_fingerprints"]["secondary_only.py"] == hashlib.sha256((secondary / "secondary_only.py").read_bytes()).hexdigest()

        # Verify clone_version_as_draft preserves secondary source_root rather than re-anchoring to primary/shared.py.
        from cairnmind.ui.schemas import CloneVersionRequest

        cloned = adapter.clone_version_as_draft("claim", sec_shared_rec["id"], CloneVersionRequest(source_version=1), pid)
        assert cloned["draft_claim"]["recorded_sha256"] == ctx_shared_sec["current_disk_sha256"]
        assert cloned["draft_claim"]["current_disk_sha256"] == ctx_shared_sec["current_disk_sha256"]

        # Verify ask() uses recorded_sha256 rather than primary's SHA when secondary file is deleted after indexing.
        (secondary / "secondary_only.py").unlink()
        ask_resp = adapter.ask(
            type("Req", (), {"query": "SEC_CONST", "scope": None, "verifier_mode": "auto"})(),
            pid,
        )
        matched_cits = [c for c in ask_resp["citations"] if c["claim_id"] == sec_fact["id"]]
        assert matched_cits and matched_cits[0]["fingerprint"] == sec_fact["recorded_sha256"]

        # Verify live verification_status() -> snapshot STALE_CODE + drift_monitor STALE when code drifts after PASS.
        checks_toml = primary / ".cairnmind" / "checks.toml"
        checks_toml.parent.mkdir(parents=True, exist_ok=True)
        checks_toml.write_text(
            f'[checks.unit]\nargv = {json.dumps([sys.executable, "-c", "print(\'ok\')"])}\n'
            'cwd = "."\ntimeout_seconds = 30\noutput_limit_bytes = 65536\nextra_inputs = []\n',
            encoding="utf-8",
            newline="\n",
        )
        subprocess.run(["git", "-C", str(primary), "add", ".cairnmind/checks.toml"], check=True)
        subprocess.run(
            ["git", "-C", str(primary), "-c", "user.name=Test", "-c", "user.email=test@localhost", "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "add check profile"],
            check=True,
        )
        task_row = next(r for r in store.list_records(pid) if r["kind"] == "task")
        run_res = run_check(store, cfg, pid, "unit", task_row["id"], worktree=primary)
        assert run_res["passed"] is True

        snap_fresh = adapter.snapshot(pid)
        task_dto_fresh = next(t for t in snap_fresh["tasks"] if t["id"] == task_row["id"])
        assert task_dto_fresh["test_gate"]["status"] == "PASS"

        # Modify tracked source file in primary -> check run becomes stale -> snapshot must emit STALE_CODE!
        (primary / "app.py").write_text("def run_task():\n    return 999\n", encoding="utf-8", newline="\n")
        snap_stale = adapter.snapshot(pid)
        task_dto_stale = next(t for t in snap_stale["tasks"] if t["id"] == task_row["id"])
        assert task_dto_stale["test_gate"]["status"] == "STALE_CODE"
        drift = adapter.drift_monitor(project_arg=pid)
        tf = next(item for item in drift["test_freshness"] if item["task_id"] == task_row["id"])
        assert tf["gate_status"] == "STALE_CODE" and tf["freshness"] == "STALE"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# #740: VCR determinism for run_repository_evaluation with Python definitions & graph
# ---------------------------------------------------------------------------


def test_repository_evaluation_vcr_determinism_with_code_definitions_and_graph(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CAIRNMIND_STORAGE_BACKEND", "sqlite")

    repo, _ = _init_repo(
        tmp_path,
        {
            **{f"docs/note{idx}.md": f"What is the value of DEFAULT_RETRY_LIMIT note {idx}?\n" for idx in range(1, 10)},
            "src/constants.py": "DEFAULT_RETRY_LIMIT = 5\n",
            "src/caller.py": "from src.constants import DEFAULT_RETRY_LIMIT\n\ndef get_limit():\n    return DEFAULT_RETRY_LIMIT\n",
            "q.json": json.dumps(
                {
                    "format_version": 1,
                    "questions": [
                        {
                            "id": "retry-limit",
                            "question": "What is the value of DEFAULT_RETRY_LIMIT?",
                            "file": "src/constants.py",
                            "answer": {"accepted": ["5"]},
                        }
                    ],
                }
            ),
        },
        name="code_def_repo",
    )

    from cairnmind.agents.repository_evaluation import run_repository_evaluation

    seen_definitions: list[str] = []

    class StubCodeOllama:
        settings = Settings(data_dir=tmp_path)

        async def model_identity(self, name: str) -> str:
            return f"{name}@sha256:{'a' * 64}"

        async def model_digest(self, name: str) -> str:
            return "sha256:" + ("a" * 64)

        async def chat(self, messages, tools=None, **kwargs):
            fmt_props = ((kwargs.get("format") or {}).get("properties") or {})
            if "supported" in fmt_props:
                return {"message": {"content": json.dumps({"reason": "Stated in quote.", "supported": True})}}
            if "names" in fmt_props:
                return {"message": {"content": json.dumps({"names": [{"name": "DEFAULT_RETRY_LIMIT", "stated": True}]})}}
            last_content = str((messages[-1].get("content") or "") if messages else "")
            if "initial_evidence" in last_content:
                payload = json.loads(last_content)
                for item in payload.get("initial_evidence", []):
                    item_id = str(item.get("id") or "")
                    if item_id.startswith("definition:"):
                        seen_definitions.append(item_id)
                target = next(
                    (
                        item
                        for item in payload.get("initial_evidence", [])
                        if "DEFAULT_RETRY_LIMIT = 5" in str(item.get("text") or "")
                    ),
                    None,
                )
                if target is None:
                    target = next(
                        (
                            item
                            for item in payload.get("citation_catalog", [])
                            if "DEFAULT_RETRY_LIMIT = 5" in str(item.get("quote_excerpt") or "")
                        ),
                        payload["initial_evidence"][0],
                    )
                return {
                    "message": {
                        "content": json.dumps(
                            {
                                "answer": "DEFAULT_RETRY_LIMIT is 5.",
                                "citations": [
                                    {
                                        "source_id": target["source_id"],
                                        "quote": "DEFAULT_RETRY_LIMIT = 5",
                                    }
                                ],
                                "unknowns": [],
                            }
                        )
                    }
                }
            return {"message": {"content": "{}"}}

        async def embed(self, texts):
            return [[0.5, 0.5] for _ in texts]

    import tempfile

    import cairnmind.agents.repository_evaluation as repo_eval_mod

    short_dir = tmp_path / "r1"
    long_spaced_dir = tmp_path / "repo eval longer spaced root"
    short_dir.mkdir()
    long_spaced_dir.mkdir()
    real_tmpdir_cls = tempfile.TemporaryDirectory

    cass_path = tmp_path / "repo_code.json"
    own_module(
        monkeypatch,
        repo_eval_mod,
        "tempfile",
        TemporaryDirectory=lambda prefix="cairnmind-repo-eval-": real_tmpdir_cls(prefix=prefix, dir=short_dir),
    )
    s1 = Settings(data_dir=tmp_path / "d1", storage_backend="sqlite", chat_model="m1", embedding_model="e1")
    rec = VcrOllama.record(StubCodeOllama(), cass_path, suite="eval_repository")
    run_repository_evaluation(s1, repo, repo / "q.json", ollama=rec)
    rec.save()
    assert seen_definitions, "Expected real AST definition:<sha256> entries during record run"

    own_module(
        monkeypatch,
        repo_eval_mod,
        "tempfile",
        TemporaryDirectory=lambda prefix="cairnmind-repo-eval-": real_tmpdir_cls(prefix=prefix, dir=long_spaced_dir),
    )
    s2 = Settings(data_dir=tmp_path / "d2", storage_backend="sqlite", chat_model="m1", embedding_model="e1")
    rep = VcrOllama.replay(cass_path)
    report2 = run_repository_evaluation(s2, repo, repo / "q.json", ollama=rep)
    assert rep.replay_hits > 0
    assert report2["status"] == "passed"

    # Also verify Retriever.graph JSON tool output + definition ranking are deterministic across different eval roots.
    from cairnmind.agents.vcr import deterministic_uuid4

    files_two = {
        "a.py": "RETRY = 5\ndef helper_fn():\n    return RETRY\n",
        "b.py": "from a import helper_fn\ndef caller_fn():\n    return helper_fn()\n",
    }
    r1_dir, _ = _init_repo(short_dir, files_two, name="cairnmind-repo-eval-11111111")
    r2_dir, _ = _init_repo(
        long_spaced_dir / "nested",
        files_two,
        name="cairnmind-repo-eval-22222222",
    )

    st1 = Settings(data_dir=tmp_path / "gd1", storage_backend="sqlite")
    st2 = Settings(data_dir=tmp_path / "gd2", storage_backend="sqlite")
    with deterministic_uuid4("same-graph-seed"):
        gs1 = Store(st1.data_dir, settings=st1)
        try:
            gp1 = gs1.add_project("g1", r1_dir)
            index_project(gs1, gp1["id"])
            g1 = Retriever(gs1, st1).graph(gp1["id"], "helper_fn")
        finally:
            gs1.close()
    with deterministic_uuid4("same-graph-seed"):
        gs2 = Store(st2.data_dir, settings=st2)
        try:
            gp2 = gs2.add_project("g1", r2_dir)
            index_project(gs2, gp2["id"])
            g2 = Retriever(gs2, st2).graph(gp2["id"], "helper_fn")
        finally:
            gs2.close()
    assert g1["nodes"] and g1["edges"] and len(g1["sources"]) >= 2
    assert request_key("chat", {"messages": [{"role": "tool", "content": json.dumps(g1)}]}) == request_key(
        "chat", {"messages": [{"role": "tool", "content": json.dumps(g2)}]}
    )

    # Out-of-worktree nodes share source_id=None; tie-break metadata + incident neighbor signatures and sort sources.
    synth_a = {
        "nodes": [
            {
                "id": "a" * 64,
                "kind": "fact",
                "label": "shared label",
                "source_id": None,
                "distance": 1,
                "provenance_outside_worktree": True,
                "metadata": {"status": "superseded", "source_kind": "note", "record_id": "rec-2", "unresolved": True},
            },
            {
                "id": "b" * 64,
                "kind": "fact",
                "label": "shared label",
                "source_id": None,
                "distance": 1,
                "provenance_outside_worktree": True,
                "metadata": {"status": "superseded", "source_kind": "note", "record_id": "rec-1", "unresolved": False},
            },
            {
                "id": "c" * 64,
                "kind": "symbol",
                "label": "shared_peer",
                "source_id": "src-anchor",
                "distance": 0,
                "metadata": {"line_start": 3, "line_end": 5},
            },
        ],
        "edges": [
            {"id": "d" * 64, "from_id": "c" * 64, "to_id": "a" * 64, "kind": "supported_by", "source_id": "src-anchor", "status": "confirmed"},
            {"id": "e" * 64, "from_id": "c" * 64, "to_id": "b" * 64, "kind": "depends_on", "source_id": "src-anchor", "status": "confirmed"},
        ],
        "sources": [
            {"id": "src-z", "uri": "file:///z.py", "sha256": "2" * 64, "historical": False},
            {"id": "src-a", "uri": "file:///a.py", "sha256": "1" * 64, "historical": True},
        ],
        "truncated": False,
        "node_budget": 30,
        "max_depth": 4,
    }
    synth_b = {
        "nodes": [
            {
                "id": "9" * 64,
                "kind": "symbol",
                "label": "shared_peer",
                "source_id": "src-anchor",
                "distance": 0,
                "metadata": {"line_start": 3, "line_end": 5},
            },
            {
                "id": "8" * 64,
                "kind": "fact",
                "label": "shared label",
                "source_id": None,
                "distance": 1,
                "provenance_outside_worktree": True,
                "metadata": {"status": "superseded", "source_kind": "note", "record_id": "rec-1", "unresolved": False},
            },
            {
                "id": "7" * 64,
                "kind": "fact",
                "label": "shared label",
                "source_id": None,
                "distance": 1,
                "provenance_outside_worktree": True,
                "metadata": {"status": "superseded", "source_kind": "note", "record_id": "rec-2", "unresolved": True},
            },
        ],
        "edges": [
            {"id": "6" * 64, "from_id": "9" * 64, "to_id": "8" * 64, "kind": "depends_on", "source_id": "src-anchor", "status": "confirmed"},
            {"id": "5" * 64, "from_id": "9" * 64, "to_id": "7" * 64, "kind": "supported_by", "source_id": "src-anchor", "status": "confirmed"},
        ],
        "sources": [
            {"id": "src-a", "uri": "file:///a.py", "sha256": "1" * 64, "historical": True},
            {"id": "src-z", "uri": "file:///z.py", "sha256": "2" * 64, "historical": False},
        ],
        "truncated": False,
        "node_budget": 30,
        "max_depth": 4,
    }
    assert request_key("chat", {"messages": [{"role": "tool", "content": json.dumps(synth_a)}]}) == request_key(
        "chat", {"messages": [{"role": "tool", "content": json.dumps(synth_b)}]}
    )

    # verify rank_definitions tie-breaks same-line entries by symbol name before node_id
    ranked = rank_definitions(
        "limit",
        [
            {"node_id": "a" * 64, "path": "x.py", "symbol": {"name": "zeta_limit", "kind": "constant", "line_start": 10}},
            {"node_id": "b" * 64, "path": "x.py", "symbol": {"name": "alpha_limit", "kind": "constant", "line_start": 10}},
        ],
    )
    assert [r["symbol"]["name"] for r in ranked] == ["alpha_limit", "zeta_limit"]
    assert normalize_for_key(f"definition:{'f' * 64}") == "definition:<NODE_ID>"
