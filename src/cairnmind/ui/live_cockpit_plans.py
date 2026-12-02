"""Plan, task, fact, and version-history endpoints for `LiveCockpitMixin`."""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import HTTPException

from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.storage.arcade import ArcadeError
from cairnmind.storage.storage_query import (
    asc,
    db_find,
    desc,
)
from cairnmind.ui.schemas import (
    TASK_OF_A_PLAN_REFUSED,
    CloneVersionRequest,
    CreateFactRequest,
    CreatePlanRequest,
    CreateTaskRequest,
    PlanStepInput,
    PromotePlanRequest,
    UpdatePlanRequest,
    classify_record_origin,
    compute_snapshot_diff,
    make_origin,
    person_act_refused,
    safe_file_fingerprint,
    utc_now,
)

log = logging.getLogger(__name__)


class _LivePlansMixin:
    """Plan, task, fact, and version endpoints mixed into `LiveCockpitMixin`."""

    if TYPE_CHECKING:
        store: Any
        settings: Any
        bus: Any
        read_only: bool

        def _resolve_project(self, project_arg: str | None) -> dict[str, Any]: ...
        def _state_rev(self, project_id: str) -> int: ...
        def snapshot(self, project_arg: str | None = None) -> dict[str, Any]: ...
        def _require_writable(self) -> None: ...

    def _project_plans(
        self,
        pid: str,
        root_path: Path,
        tasks_out: list[dict[str, Any]],
        *,
        ignore_matcher: Any = None,
    ) -> list[dict[str, Any]]:
        rows = db_find(
            self.store,
            "plans",
            {"project_id": pid},
            order_by=[desc("updated_at")],
            limit=50,
        )
        active_plan_id: str | None = None
        try:
            wt_rows = db_find(
                self.store,
                "worktree_states",
                {"project_id": pid},
                columns=["active_plan_id"],
                limit=5,
            )
            if wt_rows:
                active_plan_id = wt_rows[0].get("active_plan_id")
        except (ArcadeError, OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError) as exc:
            log.debug("Failed to read active plan from worktree_states for %s: %s", pid, exc)

        tasks_by_plan: dict[str, list[dict[str, Any]]] = {}
        for t in tasks_out:
            tasks_by_plan.setdefault(t["plan_id"], []).append(t)

        out: list[dict[str, Any]] = []
        for row in rows:
            plan_id = row["id"]
            raw_meta = row.get("metadata")
            meta = raw_meta if isinstance(raw_meta, dict) else {}
            raw_status = row.get("status") or meta.get("status")
            if raw_status in {"draft", "active", "archived"}:
                plan_status = raw_status
            elif active_plan_id and plan_id == active_plan_id:
                plan_status = "active"
            else:
                plan_status = "active" if not active_plan_id and not out else "draft"

            plan_tasks = tasks_by_plan.get(plan_id, [])
            steps = meta.get("steps") or [
                {
                    "key": t["step_key"],
                    "title": t["title"],
                    "depends_on": list(t["depends_on"]),
                    "scope": list(t["source_paths"]),
                    "acceptance_criteria": list(t["acceptance_criteria"]),
                }
                for t in plan_tasks
            ]
            linked = list(
                dict.fromkeys(
                    list(meta.get("linked_files") or [])
                    + [p for t in plan_tasks for p in t.get("source_paths") or []]
                )
            )
            fps = dict(meta.get("file_fingerprints") or {})
            for path in linked:
                if path not in fps:
                    ok, sha = safe_file_fingerprint(root_path, path, ignore_matcher=ignore_matcher)
                    if ok and sha:
                        fps[path] = sha
            out.append({
                "id": plan_id,
                "title": str(row.get("title") or plan_id),
                "goal": str(row.get("goal") or ""),
                "status": plan_status,
                "version": int(row.get("version") or 1),
                "external_ref": meta.get("external_ref") or row.get("external_ref"),
                "constraints": list(row.get("constraints") or []),
                "linked_files": linked,
                "file_fingerprints": fps,
                "steps": steps,
                "origin": classify_record_origin(row, provenance_status="VERIFIED"),
                "created_at": str(row.get("created_at") or utc_now()),
                "updated_at": str(row.get("updated_at") or row.get("created_at") or utc_now()),
            })
        return out

    def create_plan(self, req: CreatePlanRequest, project_arg: str | None = None) -> dict[str, Any]:
        raise person_act_refused()

    def update_plan(self, plan_id: str, req: UpdatePlanRequest, project_arg: str | None = None) -> dict[str, Any]:
        raise person_act_refused()

    def promote_plan(self, plan_id: str, req: PromotePlanRequest, project_arg: str | None = None) -> dict[str, Any]:
        raise person_act_refused()

    def _remember_proposed(self, pid: str, record: dict[str, Any]) -> dict[str, Any]:
        """Store a record through the Store, as proposed (a person confirms it in the workspace), on a note of its text."""
        from cairnmind.memory.secret_mask import (
            note_metadata,  # known secrets replaced in the note's indexed view (#182)
        )
        try:
            note_meta = note_metadata(self.store.settings, record["content"], {"origin": "cockpit"})
        except ValueError:
            raise HTTPException(503, "The saved secrets cannot be read, so nothing is stored.") from None
        record = {**record, "metadata": {**record["metadata"], "origin": "cockpit"}}
        # One transaction: a refused record leaves no note behind.
        with self.store.transaction() as tx:
            note = self.store.new_source(tx, pid, f"ui://record/{uuid4()}", record["content"], "manual", note_meta)
            return self.store._remember(tx, pid, record, [note["id"]])

    def create_task(self, req: CreateTaskRequest, project_arg: str | None = None) -> dict[str, Any]:
        self._require_writable()
        if req.status == "confirmed":
            raise person_act_refused()
        if req.plan_id:
            raise HTTPException(403, TASK_OF_A_PLAN_REFUSED)
        proj = self._resolve_project(project_arg)
        pid = proj["id"]
        step_key = (req.step_key or re.sub(r"[^a-z0-9]+", "-", req.title.lower()).strip("-") or uuid4().hex[:8])[:64]
        scope = [p.strip() for p in req.scope if p.strip()]
        metadata = {
            "scope": scope,
            "acceptance_criteria": [c.strip() for c in req.acceptance_criteria if c.strip()],
            "external_ref": req.external_ref.strip() if req.external_ref else None,
        }
        try:
            saved = self._remember_proposed(
                pid, {"kind": "task", "key": step_key, "content": req.title.strip(), "metadata": metadata},
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        rev = self._state_rev(pid)
        self.bus.publish("state.updated", {"state_rev": rev, "reason": "task_created", "task_id": saved["id"]})
        return {
            "ok": True,
            "task": {
                "id": saved["id"],
                "step_key": step_key,
                "title": saved["content"],
                "plan_id": "standalone-drafts",
                "plan_title": "Standalone Quick Tasks",
                "status": saved["status"],
                "state": "todo",
                "version": saved["version"],
                "evidence_verified": 0,
                "evidence_total": max(1, len(scope)),
                "evidence_status": "UNVERIFIED",
                "test_gate": {"profile_name": "default", "status": "MISSING", "sha256_short": None, "run_id": None, "ran_at": None},
                "updated_at": saved["updated_at"],
                "claim_ids": [],
                "source_paths": scope,
                "depends_on": [],
                "acceptance_criteria": metadata["acceptance_criteria"],
                "origin": classify_record_origin(saved, provenance_status="UNVERIFIED"),
                "external_ref": metadata["external_ref"],
            },
            "state_rev": rev,
        }

    def create_fact(self, req: CreateFactRequest, project_arg: str | None = None) -> dict[str, Any]:
        self._require_writable()
        proj = self._resolve_project(project_arg)
        pid = proj["id"]
        root_path = canonical_disk_path(proj["root"])
        path = (req.source_path or "").strip()
        disk_sha = ""
        if path:
            ok, sha = safe_file_fingerprint(root_path, path)
            if ok and sha:
                disk_sha = sha
        quote = req.verbatim_quote.strip()
        line_end = max(req.line_start, req.line_end)
        metadata = {
            "title": req.title.strip(),
            "source_path": path,
            "line_start": req.line_start,
            "line_end": line_end,
            "evidence": quote,
            "recorded_sha256": disk_sha,
            "requires_person_confirmation": True,
        }
        try:
            saved = self._remember_proposed(
                pid, {"kind": req.kind, "key": req.key.strip(), "content": req.content.strip(), "metadata": metadata},
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        rev = self._state_rev(pid)
        self.bus.publish("state.updated", {"state_rev": rev, "reason": "fact_created", "claim_id": saved["id"]})
        return {
            "ok": True,
            "claim": {
                "id": saved["id"],
                "kind": req.kind,
                "key": saved["key"],
                "title": metadata["title"],
                "content": saved["content"],
                "status": saved["status"],
                "provenance_status": "UNVERIFIED",
                "source_path": path,
                "line_start": req.line_start,
                "line_end": line_end,
                "verbatim_quote": quote,
                "recorded_sha256": disk_sha,
                "current_disk_sha256": disk_sha,
                "quote_survives": None,
                "drift_kind": "MATCH",
                "updated_at": saved["updated_at"],
                "task_ids": [],
                "version": saved["version"],
                "origin": classify_record_origin(saved, provenance_status="UNVERIFIED"),
            },
            "state_rev": rev,
        }

    def get_versions(
        self,
        entity_kind: str,
        entity_id: str,
        *,
        from_version: int | None = None,
        to_version: int | None = None,
        project_arg: str | None = None,
    ) -> dict[str, Any]:
        proj = self._resolve_project(project_arg)
        pid = proj["id"]
        versions: list[dict[str, Any]] = []
        if entity_kind == "plan":
            rev_rows = db_find(
                self.store,
                "plan_revisions",
                {"project_id": pid, "plan_id": entity_id},
                order_by=[asc("version")],
            )
            for r in rev_rows:
                snap = (r.get("snapshot") or {}).get("plan") or r.get("snapshot") or {}
                origin = classify_record_origin(snap)
                versions.append({
                    "version": int(r.get("version") or 1),
                    "timestamp": str(r.get("recorded_at") or utc_now()),
                    "reason": str(r.get("reason") or "save"),
                    "actor_type": "human" if origin["category"] == "HUMAN_REPO" else "agent",
                    "actor_label": origin["source_label"],
                    "origin": origin,
                    "audit_entry_id": None,
                    "summary": f"Plan revision v{r.get('version', 1)} ({r.get('reason', 'save')}).",
                    "snapshot": snap,
                })
        else:
            rev_rows = db_find(
                self.store,
                "record_revisions",
                {"project_id": pid, "record_id": entity_id},
                order_by=[asc("version")],
            )
            for r in rev_rows:
                snap = r.get("snapshot") or {}
                origin = classify_record_origin(snap)
                versions.append({
                    "version": int(r.get("version") or 1),
                    "timestamp": str(r.get("recorded_at") or snap.get("updated_at") or utc_now()),
                    "reason": "record_revision",
                    "actor_type": "human" if origin["category"] == "HUMAN_REPO" else "agent",
                    "actor_label": origin["source_label"],
                    "origin": origin,
                    "audit_entry_id": None,
                    "summary": f"Revision v{r.get('version', 1)}",
                    "snapshot": snap,
                })

        if not versions:
            snap = self.snapshot(pid)
            pool = snap.get("plans", []) if entity_kind == "plan" else snap["tasks"] if entity_kind == "task" else snap["claims"]
            found = next((item for item in pool if item["id"] == entity_id), None)
            if found is None:
                raise HTTPException(404, f"{entity_kind} not found: {entity_id}")
            origin = found.get("origin") or make_origin("ENGINE_VERIFIED", "verified")
            versions = [{
                "version": int(found.get("version") or 1),
                "timestamp": str(found.get("updated_at") or utc_now()),
                "reason": "current_state",
                "actor_type": "human" if origin["category"] == "HUMAN_REPO" else "agent",
                "actor_label": origin["source_label"],
                "origin": origin,
                "audit_entry_id": None,
                "summary": "Current state.",
                "snapshot": found,
            }]

        versions.sort(key=lambda v: v["version"])
        latest = versions[-1]["version"]
        to_v = to_version or latest
        from_v = from_version or (versions[-2]["version"] if len(versions) >= 2 else latest)
        from_entry = next((v for v in versions if v["version"] == from_v), versions[0])
        to_entry = next((v for v in versions if v["version"] == to_v), versions[-1])
        return {
            "entity_kind": entity_kind,
            "entity_id": entity_id,
            "current_version": latest,
            "from_version": from_entry["version"],
            "to_version": to_entry["version"],
            "versions": versions,
            "diff": compute_snapshot_diff(from_entry["snapshot"], to_entry["snapshot"]),
        }

    def clone_version_as_draft(
        self,
        entity_kind: str,
        entity_id: str,
        req: CloneVersionRequest,
        project_arg: str | None = None,
    ) -> dict[str, Any]:
        self._require_writable()
        history = self.get_versions(entity_kind, entity_id, project_arg=project_arg)
        chosen = next((v for v in history["versions"] if v["version"] == req.source_version), None)
        if chosen is None:
            raise HTTPException(404, f"Version v{req.source_version} not found")
        snap = chosen["snapshot"]
        suffix = req.title_suffix or f"(restored from v{req.source_version})"
        if entity_kind == "plan":
            meta = snap.get("metadata") if isinstance(snap.get("metadata"), dict) else {}
            raw_steps = snap.get("steps") or meta.get("steps") or []
            steps = [
                PlanStepInput(
                    key=str(s.get("key") or f"step-{i}"),
                    title=str(s.get("title") or s.get("content") or f"Step {i}"),
                    depends_on=list(s.get("depends_on") or []),
                    scope=list(s.get("scope") or []),
                    acceptance_criteria=list(s.get("acceptance_criteria") or []),
                )
                for i, s in enumerate(raw_steps, start=1)
                if isinstance(s, dict)
            ]
            created = self.create_plan(
                CreatePlanRequest(
                    title=f"{snap.get('title', entity_id)} {suffix}",
                    goal=str(snap.get("goal") or ""),
                    status="draft",
                    external_ref=snap.get("external_ref") or meta.get("external_ref"),
                    constraints=list(snap.get("constraints") or []),
                    linked_files=list(snap.get("linked_files") or meta.get("linked_files") or []),
                    steps=steps,
                ),
                project_arg=project_arg,
            )
            return {
                "ok": True,
                "source_version": req.source_version,
                "draft_plan": created["plan"],
                "state_rev": created["state_rev"],
            }
        if entity_kind == "claim":
            created = self.create_fact(
                CreateFactRequest(
                    kind=(
                        "decision"
                        if snap.get("kind") == "decision"
                        else "constraint"
                        if snap.get("kind") == "constraint"
                        else "fact"
                    ),
                    key=f"{snap.get('key', entity_id)}.v{req.source_version}-draft",
                    title=f"{snap.get('title', entity_id)} {suffix}",
                    content=str(snap.get("content") or ""),
                    source_path=snap.get("source_path") or None,
                    verbatim_quote=str(snap.get("verbatim_quote") or ""),
                ),
                project_arg=project_arg,
            )
            return {
                "ok": True,
                "source_version": req.source_version,
                "draft_claim": created["claim"],
                "state_rev": created["state_rev"],
            }
        created = self.create_task(
            CreateTaskRequest(
                title=f"{snap.get('title', entity_id)} {suffix}",
                scope=list(snap.get("source_paths") or []),
                acceptance_criteria=list(snap.get("acceptance_criteria") or []),
                status="draft",
            ),
            project_arg=project_arg,
        )
        return {
            "ok": True,
            "source_version": req.source_version,
            "draft_task": created["task"],
            "state_rev": created["state_rev"],
        }
