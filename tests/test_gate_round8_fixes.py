"""Release-gate Round 8 tests (#689-#692): canonical path identity, standalone parity, nested roots."""
from __future__ import annotations

import json
import subprocess
import sys
import unicodedata
from dataclasses import replace as dc_replace
from pathlib import Path

import pytest
from conftest import own_time

from cairnmind.agents.client_runtime import NativeRuntime
from cairnmind.agents.question_scope import check_scope
from cairnmind.agents.retrieval import Retriever
from cairnmind.cli_cmds.service_version import instance_id as service_instance_id
from cairnmind.config import Settings, derived_database
from cairnmind.memory.impact import _relative as impact_relative
from cairnmind.memory.memory_acts import act_context
from cairnmind.memory.plans import PlanManager
from cairnmind.memory.project_folders import folder_states
from cairnmind.memory.project_removal import apply as apply_remove
from cairnmind.memory.project_removal import find_removed
from cairnmind.memory.project_removal import plan as plan_remove
from cairnmind.memory.sessions import SessionManager
from cairnmind.memory.verification import _root as verification_root
from cairnmind.pal.path_spelling import (
    canonical_disk_path,
    ignores_case,
    match_registered_root,
    path_within,
    relative_path_within,
    resolve_under_roots,
    same_path,
)
from cairnmind.pal.runtime_sockets import workspace_namespace
from cairnmind.scip import definitions, ingest
from cairnmind.storage import arcade as arcade_module
from cairnmind.storage.arcade import RESTORE_COMMIT_TIMEOUT, ArcadeClient, ArcadeError
from cairnmind.storage.graph_transactions import GRAPH_COMMIT_TIMEOUT, GraphTransactions
from cairnmind.storage.storage_query import db_find
from cairnmind.storage.store_writer import INSTALLATION_FILE, installation
from cairnmind.store import Store
from cairnmind.terminal.cockpit_handlers import instance_id as cockpit_instance_id
from cairnmind.terminal.inspector import Inspector


def _sqlite_store(base_dir: Path) -> Store:
    data_dir = base_dir / "data"
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    return Store(data_dir, settings=settings, backend="sqlite")


def _init_git(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "Tester"],
        ["config", "user.email", "tester@example.com"],
    ):
        subprocess.run(["git", "-C", str(repo), *args], check=True)


def test_canonical_disk_path_and_writer_fingerprint_stability(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """#689: Alternate case / NFC-NFD spelling preserves writer ownership, namespaces, and hashes while blocking copies."""
    parent = tmp_path / "CaselessParent"
    parent.mkdir()
    canon_parent = canonical_disk_path(parent)
    assert canonical_disk_path(tmp_path / "nonexistent" / "leaf").name == "leaf"

    if ignores_case(parent):
        upper_data = parent / "MyData"
        lower_data = parent / "mydata"
        upper_data.mkdir()

        store1 = _sqlite_store_at(upper_data)
        try:
            id1 = store1.installation.id
            assert store1.read_only is False
        finally:
            store1.close()

        store2 = _sqlite_store_at(lower_data)
        try:
            assert store2.read_only is False
            assert store2.installation.id == id1
            assert store2.installation.copied_from is None
        finally:
            store2.close()

        store3 = _sqlite_store_at(upper_data)
        try:
            assert store3.read_only is False
            assert store3.installation.id == id1
        finally:
            store3.close()

        # Verify namespace and database derivation helpers stay identical across case spellings.
        s1 = Settings.load(upper_data, create=False)
        s2 = Settings.load(lower_data, create=False)
        assert s1.data_dir == s2.data_dir == canon_parent / "MyData"
        assert derived_database(upper_data) == derived_database(lower_data)
        assert workspace_namespace(upper_data) == workspace_namespace(lower_data)
        assert cockpit_instance_id(s1) == cockpit_instance_id(s2)
        assert service_instance_id(s1) == service_instance_id(s2)
        assert NativeRuntime(s1).socket == NativeRuntime(s2).socket

        # Real directory copy (new inode) still revokes writer role cleanly.
        copy_data = parent / "CopiedData"
        copy_data.mkdir()
        (copy_data / INSTALLATION_FILE).write_text(
            (upper_data / INSTALLATION_FILE).read_text(encoding="utf-8"),
            encoding="utf-8",
            newline="\n",
        )
        copied = installation(copy_data)
        assert copied.id != id1
        assert copied.copied_from == id1

        # Legacy raw-spelling fingerprint migrates in place through Store(Settings.load(...).data_dir, ...) too.
        raw_legacy_dir = parent / "LegacyCase"
        raw_legacy_dir.mkdir()
        alt_legacy_dir = parent / "legacycase"
        settings_legacy = Settings.load(raw_legacy_dir, create=True)
        raw_fp = _raw_fp(alt_legacy_dir)
        inst_file = raw_legacy_dir / INSTALLATION_FILE
        inst_payload = {"installation_id": "a" * 32, "bound_to": raw_fp, "created_at": "2026-01-01T00:00:00Z"}
        inst_file.write_text(json.dumps(inst_payload), encoding="utf-8", newline="\n")
        loaded_alt = Settings.load(alt_legacy_dir, create=False)
        loaded_alt.storage_backend = "sqlite"
        migrated_store = Store(loaded_alt.data_dir, settings=loaded_alt, backend="sqlite")
        try:
            assert migrated_store.read_only is False
            assert migrated_store.installation.id == "a" * 32
            assert migrated_store.installation.copied_from is None
        finally:
            migrated_store.close()
        updated_payload = json.loads(inst_file.read_text(encoding="utf-8"))
        assert updated_payload["bound_to"] == _raw_fp(canonical_disk_path(raw_legacy_dir))
        if str(alt_legacy_dir.resolve()) != str(canonical_disk_path(raw_legacy_dir)):
            assert updated_payload["bound_to"] != raw_fp
        assert settings_legacy.data_dir == canonical_disk_path(raw_legacy_dir)

        # dataclasses.replace(settings, data_dir=other_dir) with stale _origin["raw_data_dir"] opens a separate installation.
        other_dir = parent / "SeparateTarget"
        replaced_settings = dc_replace(loaded_alt, data_dir=other_dir, db_path="")
        other_store = Store(other_dir, settings=replaced_settings, backend="sqlite")
        try:
            assert other_store.installation.id != migrated_store.installation.id
            assert other_store.installation.copied_from is None
        finally:
            other_store.close()

        # Also verify Store(s.data_dir) without settings= when config.json records the legacy spelling.
        raw_legacy_dir2 = parent / "LegacyCfgDir"
        raw_legacy_dir2.mkdir()
        alt_legacy_dir2 = parent / "legacycfgdir"
        s_cfg2 = Settings.load(raw_legacy_dir2, create=True)
        s_cfg2.storage_backend = "sqlite"
        s_cfg2.save()
        cfg2_data = json.loads((raw_legacy_dir2 / "config.json").read_text(encoding="utf-8"))
        cfg2_data["data_dir"] = str(alt_legacy_dir2.resolve())
        (raw_legacy_dir2 / "config.json").write_text(json.dumps(cfg2_data), encoding="utf-8", newline="\n")
        inst_file2 = raw_legacy_dir2 / INSTALLATION_FILE
        raw_fp2 = _raw_fp(alt_legacy_dir2)
        inst_file2.write_text(
            json.dumps({"installation_id": "b" * 32, "bound_to": raw_fp2, "created_at": "2026-01-01T00:00:00Z"}),
            encoding="utf-8",
            newline="\n",
        )
        loaded_alt2 = Settings.load(alt_legacy_dir2, create=False)
        migrated_store2 = Store(loaded_alt2.data_dir, backend="sqlite")
        try:
            assert migrated_store2.read_only is False
            assert migrated_store2.installation.id == "b" * 32
            assert migrated_store2.installation.copied_from is None
        finally:
            migrated_store2.close()

        # Legacy derived_database migrates through Settings.load even when config.json omits arcade_database.
        import hashlib

        for env_key in ("CAIRNMIND_ARCADE_DB_PREFIX", "DEVBRAIN_ARCADE_DB_PREFIX"):
            monkeypatch.delenv(env_key, raising=False)
        legacy_db_dir = parent / "LegacyDbDir"
        legacy_db_dir.mkdir()
        alt_db_dir = parent / "legacydbdir"
        raw_db_digest = hashlib.sha256(str(alt_db_dir.resolve()).encode()).hexdigest()[:16]
        (legacy_db_dir / "config.json").write_text("{}", encoding="utf-8", newline="\n")
        (legacy_db_dir / "arcade" / "databases" / f"devbrain_{raw_db_digest}").mkdir(parents=True)
        loaded_legacy = Settings.load(alt_db_dir, create=False)
        assert loaded_legacy.arcade_database == f"devbrain_{raw_db_digest}"

    if sys.platform == "darwin":
        nfc_name = unicodedata.normalize("NFC", "Caf\u00e9Data")
        nfd_name = unicodedata.normalize("NFD", "Caf\u00e9Data")
        nfc_dir = parent / nfc_name
        nfd_dir = parent / nfd_name
        s_nfc = _sqlite_store_at(nfc_dir)
        try:
            nid = s_nfc.installation.id
            assert s_nfc.read_only is False
        finally:
            s_nfc.close()

        s_nfd = _sqlite_store_at(nfd_dir)
        try:
            assert s_nfd.read_only is False
            assert s_nfd.installation.id == nid
            assert s_nfd.installation.copied_from is None
        finally:
            s_nfd.close()


def _raw_fp(path: Path) -> str:
    import hashlib

    from cairnmind.storage.store_writer import machine_identity

    resolved = path.expanduser().resolve()
    text = "\0".join((machine_identity(), str(resolved), str(resolved.stat().st_ino)))
    return hashlib.sha256(text.encode()).hexdigest()


def _sqlite_store_at(data_dir: Path) -> Store:
    settings = Settings.load(data_dir, create=True)
    settings.storage_backend = "sqlite"
    settings.save()
    return Store(data_dir, settings=settings, backend="sqlite")


def test_project_root_registration_and_lookup_respect_case_and_unicode(tmp_path: Path) -> None:
    """#690: add_project, add_project_root, resolve_project, removal, and worktree lookups match alternate spellings."""
    if not ignores_case(tmp_path) and sys.platform != "darwin":
        assert same_path(tmp_path / "a", tmp_path / "a") is True
        assert same_path("", tmp_path) is False
        return

    repo = tmp_path / "MyProject"
    sub = repo / "SubPkg"
    sub.mkdir(parents=True)
    extra = tmp_path / "ExtraRoot"
    extra.mkdir()
    _init_git(repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("myproj", repo)
        pid = proj["id"]

        alt_repo = tmp_path / "myproject"
        alt_sub = alt_repo / "subpkg"
        alt_extra = tmp_path / "extraroot"

        # Duplicate project registration with alternate casing must be rejected.
        with pytest.raises(ValueError, match="already registered"):
            store.add_project("other", alt_repo)

        # Duplicate project_root registration on same or different project must be prevented.
        store.add_project_root(pid, extra)
        store.add_project_root(pid, alt_extra)
        roots = db_find(store, "project_roots", {"project_id": pid}, columns=("path",))
        assert len(roots) == 2

        other = store.add_project("second", tmp_path / "SecondRepo")
        with pytest.raises(ValueError, match="already belongs to another project"):
            store.add_project_root(other["id"], alt_extra)

        # Lookup paths using alternate casing resolve identically.
        assert store.resolve_project(alt_repo)["id"] == pid
        assert store.resolve_project(alt_sub)["id"] == pid
        assert store.resolve_project(alt_extra, recorded=True)["id"] == pid
        assert verification_root(store, pid, alt_repo) == Path(proj["root"])
        assert check_scope(store, pid, alt_extra).root == canonical_disk_path(extra)
        assert act_context(store, pid, alt_repo)["branch"] == "main"
        assert len(folder_states(store, proj)) == 2
        assert Path(PlanManager(store)._worktree(store, pid, alt_repo)) == Path(proj["root"])
        assert SessionManager(store, store.settings)._root(pid, str(alt_repo))[1] == proj["root"]
        assert Inspector(store)._scope(pid, str(alt_extra))[1] == canonical_disk_path(extra)

        # Removing an extra root or whole project and restoring works across case variants.
        plan_extra = plan_remove(store.settings, store, proj, Path(alt_extra))
        apply_remove(store, plan_extra)
        assert len(db_find(store, "project_roots", {"project_id": pid})) == 1

        plan_all = plan_remove(store.settings, store, proj)
        apply_remove(store, plan_all)
        removed_row = find_removed(store, str(alt_repo), canonical_disk_path(alt_repo))
        assert removed_row is not None and removed_row["id"] == pid
        restored = store.add_project("myproj", alt_repo, restore=True)
        assert restored["id"] == pid

        if sys.platform == "darwin":
            nfc_proj_dir = tmp_path / unicodedata.normalize("NFC", "Caf\u00e9Repo")
            nfd_proj_dir = tmp_path / unicodedata.normalize("NFD", "Caf\u00e9Repo")
            nfc_proj_dir.mkdir()
            cp = store.add_project("cafe-proj", nfc_proj_dir)
            assert store.resolve_project(nfd_proj_dir)["id"] == cp["id"]
            assert path_within(nfd_proj_dir / "nested", nfc_proj_dir)
            assert match_registered_root(nfd_proj_dir, [cp["root"]]) == cp["root"]

        # Deleted/missing root with alternate spelling still computes relative POSIX path safely.
        deleted_root = tmp_path / "DeletedRoot"
        deleted_root.mkdir()
        deleted_root.rmdir()
        alt_deleted_mod = str(tmp_path / "deletedroot" / "pkg" / "mod.py")
        assert relative_path_within(alt_deleted_mod, deleted_root) == "pkg/mod.py"
        assert impact_relative(alt_deleted_mod, deleted_root, {deleted_root}) == "pkg/mod.py"
    finally:
        store.close()


def test_nested_registered_root_ownership_and_reattribution(tmp_path: Path) -> None:
    """#692: Files inside a nested registered root are attributed to the deepest owning root for retrieval & defs."""
    outer = tmp_path / "repo"
    nested = outer / "pkg0"
    nested.mkdir(parents=True)
    _init_git(outer)
    (outer / "top.py").write_text("TOP_CONST = 1\n", encoding="utf-8", newline="\n")
    (nested / "nested_mod.py").write_text(
        "NESTED_SECRET_TOKEN = 42\n\ndef nested_helper():\n    return NESTED_SECRET_TOKEN\n",
        encoding="utf-8",
        newline="\n",
    )
    subprocess.run(["git", "-C", str(outer), "add", "."], check=True)
    subprocess.run(["git", "-C", str(outer), "commit", "-qm", "init"], check=True)

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("nested-own", outer)
        pid = proj["id"]

        # 1. Index first while only outer root exists: nested_mod.py is initially under outer.
        res1 = ingest.index_project(store, pid)
        assert res1["changed"] == 2

        # 2. Register nested root AFTER initial indexing, then re-index (unchanged file content):
        # unchanged file under pkg0 must re-bind metadata.root & relative_path to nested!
        store.add_project_root(pid, nested)
        res2 = ingest.index_project(store, pid)
        assert res2["changed"] == 0

        nested_src = store.find(
            "sources",
            {"project_id": pid, "is_current": True, "uri": str(nested / "nested_mod.py")},
        )
        assert len(nested_src) == 1
        assert same_path(nested_src[0]["metadata"]["root"], nested)
        assert nested_src[0]["metadata"]["relative_path"] == "nested_mod.py"

        top_src = store.find("sources", {"project_id": pid, "is_current": True, "uri": str(outer / "top.py")})[0]
        nested_id = nested_src[0]["id"]
        top_id = top_src["id"]

        retriever = Retriever(store, store.settings)
        # Visible in nested worktree, excluded from outer worktree.
        nested_hits = retriever.search(pid, "NESTED_SECRET_TOKEN", worktree=nested)
        outer_hits = retriever.search(pid, "NESTED_SECRET_TOKEN", worktree=outer)
        assert any(h.get("source_id") == nested_id for h in nested_hits)
        assert not any(h.get("source_id") == nested_id for h in outer_hits)

        top_outer_hits = retriever.search(pid, "TOP_CONST", worktree=outer)
        top_nested_hits = retriever.search(pid, "TOP_CONST", worktree=nested)
        assert any(h.get("source_id") == top_id for h in top_outer_hits)
        assert not any(h.get("source_id") == top_id for h in top_nested_hits)

        defs_nested = definitions.find_definitions(store, retriever, pid, "Where is NESTED_SECRET_TOKEN?", [], worktree=nested)
        defs_outer = definitions.find_definitions(store, retriever, pid, "Where is NESTED_SECRET_TOKEN?", [], worktree=outer)
        assert any(d["path"] == "nested_mod.py" for d in defs_nested)
        assert defs_outer == []

        inspector = Inspector(store)
        nested_sources = [row["uri"] for row in inspector.page("sources", pid, worktree=nested)["items"]]
        outer_sources = [row["uri"] for row in inspector.page("sources", pid, worktree=outer)["items"]]
        assert str(nested / "nested_mod.py") in nested_sources
        assert str(nested / "nested_mod.py") not in outer_sources
        assert str(outer / "top.py") in outer_sources
        assert str(outer / "top.py") not in nested_sources
    finally:
        store.close()


def test_nested_root_added_before_first_index(tmp_path: Path) -> None:
    """#692: Registering nested root before initial index also attributes deepest root on first pass."""
    outer = tmp_path / "repo2"
    nested = outer / ".worktrees" / "wt1"
    nested.mkdir(parents=True)
    _init_git(outer)
    (outer / "base.py").write_text("BASE_FLAG = True\n", encoding="utf-8", newline="\n")
    (nested / "feature.py").write_text("FEATURE_FLAG = True\n", encoding="utf-8", newline="\n")

    store = _sqlite_store(tmp_path)
    try:
        proj = store.add_project("nested-pre", outer)
        pid = proj["id"]
        store.add_project_root(pid, nested)
        res = ingest.index_project(store, pid)
        assert (res["changed"], res["unchanged"]) == (2, 1)

        src = store.find("sources", {"project_id": pid, "is_current": True, "uri": str(nested / "feature.py")})[0]
        assert same_path(src["metadata"]["root"], nested)
        assert src["metadata"]["relative_path"] == "feature.py"

        retriever = Retriever(store, store.settings)
        assert any(h.get("source_id") == src["id"] for h in retriever.search(pid, "FEATURE_FLAG", worktree=nested))
        assert not any(h.get("source_id") == src["id"] for h in retriever.search(pid, "FEATURE_FLAG", worktree=outer))

        outside = tmp_path / "outside.py"
        outside.write_text("OUT = 1\n", encoding="utf-8", newline="\n")
        link_file = outer / "escape.py"
        try:
            link_file.symlink_to(outside)
        except OSError:
            link_file = None
        if link_file is not None:
            resolved_link = resolve_under_roots(link_file, [outer, nested])
            assert resolved_link is not None
            assert same_path(resolved_link[0], outer)
            assert resolved_link[1] == "escape.py"
    finally:
        store.close()


def test_server_command_retries_transient_security_config_save_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#694: Retry transient server-users.jsonl save failures on create/drop user mutations."""
    settings = Settings.load(tmp_path / "data", create=False)
    settings.arcade_password = "test-password"
    client = ArcadeClient(settings)
    try:
        sleeps: list[float] = []
        own_time(monkeypatch, arcade_module, sleep=sleeps.append)

        class _FakeResp:
            def json(self) -> dict:
                return {"result": "ok"}

        transient = ArcadeError("ArcadeDB HTTP 403: Error on saving security configuration", status_code=403)
        calls = 0

        def fake_transient(_method: str, _path: str, **_kwargs):
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise transient
            return _FakeResp()

        monkeypatch.setattr(client, "_request", fake_transient)
        assert client.server_command('create user {"name": "cm_x"}') == {"result": "ok"}
        assert calls == 3
        assert sleeps == [0.05, 0.1]

        # Exhausting all 4 retries re-raises on the 5th attempt.
        sleeps.clear()
        calls = 0

        def fake_always_transient(_method: str, _path: str, **_kwargs):
            nonlocal calls
            calls += 1
            raise transient

        monkeypatch.setattr(client, "_request", fake_always_transient)
        with pytest.raises(ArcadeError, match="Error on saving security configuration"):
            client.server_command("drop user cm_x")
        assert calls == 5
        assert sleeps == [0.05, 0.1, 0.2, 0.4]

        # Non-matching 403 error raises immediately without retrying.
        sleeps.clear()
        calls = 0

        def fake_forbidden(_method: str, _path: str, **_kwargs):
            nonlocal calls
            calls += 1
            raise ArcadeError("ArcadeDB HTTP 403: Forbidden", status_code=403)

        monkeypatch.setattr(client, "_request", fake_forbidden)
        with pytest.raises(ArcadeError, match="Forbidden"):
            client.server_command('create user {"name": "cm_x"}')
        assert calls == 1
        assert sleeps == []

        # Non-user server command is not retried even on saving security config errors.
        sleeps.clear()
        calls = 0
        monkeypatch.setattr(client, "_request", fake_always_transient)
        with pytest.raises(ArcadeError, match="Error on saving security configuration"):
            client.server_command("create database demo")
        assert calls == 1
        assert sleeps == []
    finally:
        client.close()


def test_graph_transactions_uses_extended_commit_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#697: Bounded graph writes pass GRAPH_COMMIT_TIMEOUT (120s) to store.transaction()."""
    assert GRAPH_COMMIT_TIMEOUT == RESTORE_COMMIT_TIMEOUT == 120
    assert GraphTransactions.timeout == (GRAPH_COMMIT_TIMEOUT,)

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git(repo)
    store = _sqlite_store(tmp_path)
    try:
        project_id = store.add_project("graph-timeout", repo)["id"]
        seen_timeouts: list[tuple[object, ...]] = []
        real_transaction = store.transaction

        def spying_transaction(*args, **kwargs):
            seen_timeouts.append(args)
            return real_transaction(*args, **kwargs)

        monkeypatch.setattr(store, "transaction", spying_transaction)
        batches = GraphTransactions(store, project_id)
        batches.commit()
        assert seen_timeouts == [(GRAPH_COMMIT_TIMEOUT,)]
    finally:
        store.close()
