"""Atomic, versioned project plans shared by independent coding clients.

Plan definitions own task identity and dependencies. Progress remains a regular
memory-record mutation, with a compare-and-swap on both task and plan versions.
"""
from __future__ import annotations

import hashlib
import heapq
import json
from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from cairnmind.memory.confirmation import (
    MARK,
    PLAN_CONTEXT_KEPT,
    ConfirmationRefused,
    VerdictKept,
    kept_step_refusal,
    kept_verdict,
)
from cairnmind.memory.secret_mask import note_metadata
from cairnmind.pal.path_spelling import canonical_disk_path, match_registered_root
from cairnmind.storage.domain_types import PlanRecord, TaskRecord
from cairnmind.storage.sql import clean_row, json_text, unregistered_root, utc_now
from cairnmind.storage.storage_query import (
    FilterNode,
    asc,
    db_delete_where,
    db_find,
    db_find_one,
    db_insert_document,
    db_update_where,
    eq,
    is_in,
    is_null,
    ne,
)
from cairnmind.store import (
    ORIGIN_EVIDENCE_ANCHORED,
    ORIGIN_EVIDENCE_DEGRADED,
    ORIGIN_METADATA,
    degraded_origin,
    outcome_changed,
)

_EVIDENCE_FIELDS = {
    "test_passed", "test_source_ids", "review_passed", "review_source_ids",
    "acceptance_passed", "acceptance_source_ids", "check_run_ids",
    "verification_status", "verified", "machine_verified",
}
_MANAGED_FIELDS = {"plan_ref", "step_key", "step_index", "plan_context_hash", "plan_archived", "worktree", "root", "worktree_root"}


def _digest(value: Any) -> str:
    return hashlib.sha256(json_text(value).encode()).hexdigest()


def _version(value: Any, label: str) -> None:
    if type(value) is not int or value < 1:
        raise ValueError(f"{label} must be a positive integer")


def _active_tasks_where(project_id: str) -> list[FilterNode]:
    return [eq("project_id", project_id), eq("kind", "task"), ne("status", "superseded")]


def _legacy_order(task: TaskRecord | Mapping[str, Any]) -> tuple[int, str, str]:
    meta = task.get("metadata") or {}
    return meta.get("step_index", 2**63), str(task.get("created_at", "")), task["id"]


def _legacy_tasks(tx: Any, project_id: str, group: str) -> list[TaskRecord]:
    """The active tasks of an old `metadata.plan_id` group, as adopt_legacy adopts them."""
    return [
        cast(TaskRecord, clean_row(row))
        for row in db_find(tx, "records", _active_tasks_where(project_id))
        if row["metadata"].get("plan_id") == group
    ]


def legacy_groups(store: Any, project_id: str) -> dict[str, Any]:
    """The old `metadata.plan_id` groups of a project that can be adopted (#305), each with its tasks in the
    order the plan will have them. Read-only. A group any task of which already belongs to a plan is managed
    (adopt_legacy refuses it) and is not listed. `confirmed` counts the tasks only a person may change."""
    from cairnmind.memory.confirmation import confirmed_by
    found: dict[str, list[TaskRecord]] = {}
    with store.transaction() as tx:
        store._require_project(tx, project_id)
        for row in db_find(tx, "records", _active_tasks_where(project_id)):
            task = cast(TaskRecord, clean_row(row))
            group = (task.get("metadata") or {}).get("plan_id")
            if isinstance(group, str) and group.strip():
                found.setdefault(group, []).append(task)
    groups = []
    for group, tasks in sorted(found.items()):
        if any((task.get("metadata") or {}).get("plan_ref") for task in tasks):
            continue
        tasks.sort(key=_legacy_order)
        groups.append({"group": group, "confirmed": sum(bool(kept_verdict(task)) for task in tasks),
                       "tasks": [{"id": task["id"], "version": task["version"], "content": task["content"],
                                  "status": task["status"], "state": (task.get("metadata") or {}).get("state", "todo"),
                                  "confirmed_by": confirmed_by(task)} for task in tasks]})
    return {"groups": groups}


def _tasks(tx: Any, project_id: str, plan: PlanRecord | Mapping[str, Any]) -> list[dict[str, Any]]:
    step_ids = list(plan.get("step_ids") or [])
    rows = [
        clean_row(row)
        for row in db_find(tx, "records", [eq("project_id", project_id), is_in("id", step_ids)])
    ] if step_ids else []
    by_id = {task["id"]: task for task in rows}
    if set(by_id) != set(step_ids):
        raise ValueError("Plan references missing tasks")
    return [by_id[task_id] for task_id in step_ids]


def _plan_graph(
    store: Any,
    tx: Any,
    plan: PlanRecord | Mapping[str, Any],
    tasks: Sequence[TaskRecord | Mapping[str, Any]],
) -> None:
    node_id = f"plan:{plan['id']}"
    sources = list(plan.get("source_ids") or [])
    store.upsert_node({"id": node_id, "project_id": plan["project_id"], "kind": "plan",
                       "label": plan["title"], "source_id": sources[-1] if sources else None,
                       "metadata": {"plan_id": plan["id"], "version": plan["version"],
                                    "goal": plan["goal"], "constraints": plan.get("constraints", [])}}, tx)
    db_delete_where(tx, "edges", [eq("from_id", node_id), is_in("kind", ("has_step", "supported_by"))])
    for source_id in sources:
        source = db_find_one(tx, "sources", {"id": source_id}, required=True)
        if source is None:
            raise ValueError(f"Unknown source: {source_id}")
        target = f"source:{source_id}"
        store.upsert_node({"id": target, "project_id": plan["project_id"], "kind": "source",
                           "label": source["uri"], "source_id": source_id,
                           "metadata": {"source_id": source_id, "source_kind": source["kind"]}}, tx)
        store.upsert_edge({"id": _digest([node_id, "supported_by", target]),
                           "project_id": plan["project_id"], "from_id": node_id, "to_id": target,
                           "kind": "supported_by", "source_id": source_id}, tx)
    for task in tasks:
        target = f"record:{task['id']}"
        store.upsert_edge({"id": _digest([node_id, "has_step", target]),
                           "project_id": plan["project_id"], "from_id": node_id, "to_id": target,
                           "kind": "has_step", "source_id": sources[-1] if sources else None}, tx)


def _revision(
    store: Any,
    tx: Any,
    plan: PlanRecord | Mapping[str, Any],
    tasks: Sequence[TaskRecord | Mapping[str, Any]],
    reason: str,
) -> None:
    db_insert_document(tx, "plan_revisions", {
        "id": f"{plan['id']}:{plan['version']}", "project_id": plan["project_id"],
        "plan_id": plan["id"], "version": plan["version"], "reason": reason,
        "snapshot": {"plan": plan, "tasks": tasks}, "recorded_at": utc_now(),
    })
    _plan_graph(store, tx, plan, tasks)


def note_task_mutation(
    store: Any,
    tx: Any,
    task: TaskRecord | Mapping[str, Any],
    expected_plan_version: int,
) -> None:
    """Called inside Store's task transaction; a failed plan CAS rolls it all back."""
    plan_id = (task.get("metadata") or {}).get("plan_ref")
    if not plan_id:
        return
    plan = db_find_one(tx, "plans", {"id": plan_id, "project_id": task["project_id"]})
    _version(expected_plan_version, "expected_plan_version")
    if not plan or plan["version"] != expected_plan_version:
        raise ValueError("Plan version conflict; read the current plan and retry")
    if task["id"] not in plan["step_ids"]:
        raise ValueError("Task is not an active member of its plan")
    current_origin = store.current_origin()
    if current_origin:
        task_meta = task.get("metadata") or {}
        task_origin = {k: task_meta[k] for k in ORIGIN_METADATA if k in task_meta}
        stamped_origin = dict(task_origin or current_origin)
        if str(plan.get("origin_client", "")).startswith("mcp:"):
            stamped_origin.update({k: plan[k] for k in ORIGIN_METADATA if k in plan})
            stamped_origin["origin_evidence"] = ORIGIN_EVIDENCE_DEGRADED
        elif plan.get("origin_evidence") == ORIGIN_EVIDENCE_DEGRADED:
            stamped_origin["origin_evidence"] = ORIGIN_EVIDENCE_DEGRADED
    else:
        stamped_origin = {}
    plan.update(version=plan["version"] + 1, updated_at=utc_now(), **stamped_origin)
    db_update_where(tx, "plans", set_fields=plan, where={"id": plan_id, "version": expected_plan_version})
    _revision(store, tx, plan, _tasks(tx, task["project_id"], plan), "task_progress")


class PlanManager:
    def __init__(self, store: Any) -> None:
        self.store = store

    def _worktree(self, tx: Any, project_id: str, worktree: Path | str | None) -> str:
        project = db_find_one(tx, "projects", [eq("id", project_id), is_null("removed_at")])
        if project is None:
            raise ValueError(f"Unknown project: {project_id}")
        requested = worktree if worktree is not None else project["root"]
        rows = db_find(tx, "project_roots", {"project_id": project_id}, columns=("path",))
        matched = match_registered_root(requested, [row["path"] for row in rows])
        if matched is None:
            raise ValueError(unregistered_root(canonical_disk_path(requested), project))
        return matched

    def get(self, project_id: str, plan_id: str) -> dict[str, Any]:
        with self.store.transaction() as tx:
            self.store._require_project(tx, project_id)
            plan = db_find_one(tx, "plans", {"id": plan_id, "project_id": project_id}, required=True)
            if plan is None:
                raise ValueError(f"Unknown plan: {plan_id}")
            return {"plan": plan, "tasks": _tasks(tx, project_id, plan)}

    def list(self, project_id: str) -> list[PlanRecord]:
        self.store._require_project(self.store, project_id)
        return [
            cast(PlanRecord, clean_row(row))
            for row in db_find(self.store, "plans", {"project_id": project_id}, order_by=(asc("created_at"), asc("id")))
        ]

    def activate(self, project_id: str, plan_id: str, worktree: Path | str | None = None) -> dict[str, Any]:
        with self.store.transaction() as tx:
            root = self._worktree(tx, project_id, worktree)
            db_find_one(tx, "plans", {"id": plan_id, "project_id": project_id}, columns=("id",), required=True)
            state_id = _digest([project_id, root])
            old = db_find_one(tx, "worktree_states", {"id": state_id})
            if old and old["active_plan_id"] == plan_id:
                return old
            now = utc_now()
            state = {"id": state_id, "project_id": project_id, "worktree": root,
                     "active_plan_id": plan_id, "version": old["version"] + 1 if old else 1,
                     "created_at": old["created_at"] if old else now, "updated_at": now}
            if old:
                db_update_where(tx, "worktree_states", set_fields=state, where={"id": state_id})
            else:
                db_insert_document(tx, "worktree_states", state)
            return state

    def save(
        self,
        project_id: str,
        plan: dict[str, Any],
        steps: list[dict[str, Any]],
        idempotency_key: str,
        expected_version: int | None = None,
        task_versions: dict[str, int] | None = None,
        worktree: Path | str | None = None,
        activate: bool = False,
    ) -> dict[str, Any]:
        return self._save(project_id, plan, steps, idempotency_key, expected_version,
                          task_versions, worktree, activate)

    def _save(
        self,
        project_id: str,
        plan: Any,
        steps: Any,
        idempotency_key: str,
        expected_version: int | None,
        task_versions: dict[str, int] | None,
        worktree: Path | str | None,
        activate: bool,
        adoption: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(plan, dict) or not isinstance(steps, list):
            raise ValueError("Plan must be an object and steps a list")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("idempotency_key must be nonempty text")
        if type(activate) is not bool:
            raise ValueError("activate must be a boolean")
        if task_versions is not None and not isinstance(task_versions, dict):
            raise ValueError("task_versions must map task IDs to versions")
        # Hash the caller's full request, not allocated IDs or resulting timestamps.
        payload = {"project_id": project_id, "plan": plan, "steps": steps,
                   "expected_version": expected_version, "task_versions": task_versions,
                   "worktree": str(worktree) if worktree is not None else None,
                   "activate": activate, "adoption": adoption["group"] if adoption else None}
        payload_hash = _digest(payload)
        request_id = _digest([project_id, idempotency_key])
        from cairnmind.memory.verification import completion_preflight_for_plan
        with (
            completion_preflight_for_plan(
                self.store, project_id, steps, worktree, plan_id=plan.get("id")
            ),
            self.store.transaction() as tx,
        ):
            self.store._require_project(tx, project_id)
            root = self._worktree(tx, project_id, worktree)
            request = db_find_one(tx, "plan_requests", {"id": request_id})
            if request:
                if request["payload_hash"] != payload_hash:
                    raise ValueError("Idempotency key was already used for a different payload")
                return {**deepcopy(request["result"]), "replayed": True}
            old = None
            if plan.get("id"):
                old = db_find_one(tx, "plans", {"id": plan["id"], "project_id": project_id})
                if not old:
                    raise ValueError("Cannot update an unknown plan")
            if old:
                _version(expected_version, "expected_version")
                if expected_version != old["version"]:
                    raise ValueError("Plan version conflict; read the current plan and retry")
            elif expected_version is not None:
                raise ValueError("A new plan cannot have expected_version")
            title = plan.get("title", old["title"] if old else None)
            goal = plan.get("goal", old["goal"] if old else "")
            constraints = plan.get("constraints", old["constraints"] if old else [])
            if not isinstance(title, str) or not title.strip() or not isinstance(goal, str):
                raise ValueError("Plan requires a nonempty title and a text goal")
            if not isinstance(constraints, list) or not all(isinstance(c, str) and c.strip() for c in constraints):
                raise ValueError("Plan constraints must be nonempty strings")
            plan_id = old["id"] if old else str(uuid4())
            previous = _tasks(tx, project_id, old) if old else []
            # A person who confirms a plan confirms its title, goal and constraints with the steps (the audit
            # hashes them). While a step still carries that confirmation, only a person changes them (#177).
            differs = [name for name, new in (("title", title), ("goal", goal), ("constraints", constraints))
                       if old and new != old[name]]
            if differs and not self.store._persons_act() and any(
                    kept_verdict(task) and ((task.get("metadata") or {}).get("confirmation") or {}).get("route") == "confirm_plan"
                    for task in previous):
                raise ConfirmationRefused(PLAN_CONTEXT_KEPT.format(them=" and ".join(differs)))
            existing_by_id: dict[str, dict[str, Any]] = {task["id"]: dict(task) for task in previous}
            if adoption:
                existing_by_id.update(adoption["tasks"])
            existing_by_key = {task["metadata"].get("step_key", task["key"]): task
                               for task in existing_by_id.values()}
            supplied_versions = task_versions or {}
            if set(supplied_versions) - set(existing_by_id):
                raise ValueError("task_versions contains unknown task IDs")
            for task_id, task in existing_by_id.items():
                expected = supplied_versions.get(task_id)
                if adoption and task_versions is None:
                    expected = task["version"]
                _version(expected, f"task_versions[{task_id}]")
                if expected != task["version"]:
                    raise ValueError("Task version conflict; read the current tasks and retry")
            definitions, ids, used_ids = {}, {}, set()
            for step in steps:
                if not isinstance(step, dict):
                    raise ValueError("Each plan step must be an object")
                key = step.get("key")
                if not isinstance(key, str) or not key.strip() or key in definitions:
                    raise ValueError("Plan step keys must be unique nonempty strings")
                content, dependencies = step.get("content"), step.get("depends_on", [])
                if not isinstance(content, str) or not content.strip():
                    raise ValueError("Step content must be nonempty text")
                if not isinstance(dependencies, list) or not all(isinstance(d, str) for d in dependencies):
                    raise ValueError("Step depends_on must contain local step keys")
                if len(set(dependencies)) != len(dependencies):
                    raise ValueError("Step dependencies must not contain duplicates")
                existing = existing_by_id.get(step["id"]) if step.get("id") else existing_by_key.get(key)
                if step.get("id") and not existing:
                    raise ValueError("Step ID must identify an existing member of this plan")
                task_id = existing["id"] if existing else str(uuid4())
                if task_id in used_ids:
                    raise ValueError("A task may occur only once in a plan")
                used_ids.add(task_id)
                metadata = step.get("metadata", {})
                if not isinstance(metadata, dict):
                    raise ValueError("Step metadata must be an object")
                if _MANAGED_FIELDS.intersection(metadata) or "depends_on" in metadata:
                    raise ValueError("Managed step fields and depends_on are assigned by PlanManager")
                for field in _EVIDENCE_FIELDS:
                    if field in metadata and (not existing or metadata[field] != existing["metadata"].get(field)):
                        raise ValueError("Plan definitions cannot inject verification or completion evidence")
                if "state" in metadata and metadata["state"] != (existing["metadata"].get("state", "todo") if existing else "todo"):
                    raise ValueError("Plan definitions preserve progress; new steps must start todo")
                step_sources = step.get("source_ids", [])
                if not isinstance(step_sources, list) or not all(isinstance(sid, str) and sid.strip() for sid in step_sources):
                    raise ValueError("Step source_ids must be a list of nonempty source ID strings")
                updates = {k: deepcopy(v) for k, v in metadata.items()
                           if k not in _EVIDENCE_FIELDS and k != "state"}
                definitions[key] = {
                    "step": step,
                    "existing": existing,
                    "metadata": updates,
                    "source_ids": list(dict.fromkeys(step_sources)),
                }
                ids[key] = task_id
            # Validate the entire final graph before touching any record. Ordering of
            # old edges cannot turn a valid reversal into a transient false cycle.
            order, keys = [], list(definitions)
            indices = {key: index for index, key in enumerate(keys)}
            remaining, dependents = {}, {key: [] for key in keys}
            for key, definition in definitions.items():
                dependencies = definition["step"].get("depends_on", [])
                remaining[key] = len(dependencies)
                for dependency in dependencies:
                    if dependency not in definitions:
                        raise ValueError("Plan dependency must identify a step in the final plan")
                    dependents[dependency].append(key)
            ready = [indices[key] for key in keys if not remaining[key]]
            heapq.heapify(ready)
            while ready:
                key = keys[heapq.heappop(ready)]
                order.append(key)
                for dependent in dependents[key]:
                    remaining[dependent] -= 1
                    if not remaining[dependent]:
                        heapq.heappush(ready, indices[dependent])
            if len(order) != len(definitions):
                raise ValueError("Plan dependencies must not contain a cycle")
            removed = {task["id"]: dict(task) for task in previous if task["id"] not in used_ids}
            if removed:
                for row in db_find(tx, "records", _active_tasks_where(project_id)):
                    if row["id"] not in existing_by_id and set(row["metadata"].get("depends_on", [])).intersection(removed):
                        raise ValueError("Cannot archive a step still required by an active task outside this plan")
            plan_text = json_text(payload)
            source = self.store.snapshot(
                project_id,
                f"plan://{plan_id}",
                plan_text,
                "plan",
                note_metadata(
                    self.store.settings,
                    plan_text,
                    {"origin": "plan_request", "plan_id": plan_id, "idempotency_key": idempotency_key},
                ),
            )
            context_hash = _digest({"title": title, "goal": goal, "constraints": constraints})
            # Final keys are unique, but a valid simultaneous key swap must not
            # collide with the old ownership while records are being rewritten.
            for task in existing_by_id.values():
                fields: dict[str, Any] = {"active_key": None}
                if any(k in task["metadata"] for k in ("worktree", "root", "worktree_root")):
                    fields["metadata"] = {key: value for key, value in task["metadata"].items()
                                          if key not in {"worktree", "root", "worktree_root"}}
                db_update_where(tx, "records", set_fields=fields, where={"id": task["id"]})
            saved: dict[str, Any] = {}
            changed_steps = False
            for key in order:
                definition = definitions[key]
                step, existing = definition["step"], definition["existing"]
                metadata = {**definition["metadata"], "plan_ref": plan_id, "step_key": key,
                            "step_index": indices[key], "depends_on": [ids[d] for d in step.get("depends_on", [])],
                            "plan_context_hash": context_hash, "plan_archived": False}
                if not existing:
                    metadata["state"] = "todo"
                elif adoption:
                    # Adoption retains old *reported* evidence. It creates no
                    # check_run and never upgrades those reports to verification.
                    for field in ("acceptance_passed", "acceptance_source_ids", "test_passed",
                                  "test_source_ids", "review_passed", "review_source_ids"):
                        if field in existing["metadata"]:
                            metadata[field] = deepcopy(existing["metadata"][field])
                record: dict[str, Any] = {"id": ids[key], "kind": "task", "key": f"plan:{plan_id}:{key}",
                          "content": step["content"], "metadata": metadata}
                if existing:
                    record["expected_version"] = existing["version"]
                    if differs and not self.store._persons_act() and existing.get("status") == "confirmed":
                        mark = (existing.get("metadata") or {}).get(MARK)
                        if isinstance(mark, dict) and (
                            mark.get("route") == "confirm_plan"
                            or (
                                mark.get("by") == "import"
                                and (
                                    not mark.get("confirmed_by")
                                    or any(
                                        isinstance(claim, dict) and claim.get("action") == "confirm_plan"
                                        for claim in (mark.get("confirmed_by") or [])
                                    )
                                )
                            )
                        ):
                            record["status"] = "proposed"
                sources = list(dict.fromkeys([source["id"]] + definition["source_ids"] + (existing["source_ids"] if existing else [])))
                # Only a step whose stored result differs carries the writer's mark (decided inside _remember on
                # what it stores, so a field the write drops counts too); an unchanged step keeps its own.
                try:
                    saved[key] = self.store._remember(tx, project_id, record, sources, managed_batch=True,
                                                      mark_only_changes=True, completion_worktree=worktree)
                except VerdictKept as refusal:
                    # A step a person confirmed is changed only by a person (#177): the step is named.
                    raise ConfirmationRefused(kept_step_refusal(key, refusal, bool(adoption),
                                                                (existing or {}).get("content"))) from None
                step_sources_added = bool(existing) and any(
                    sid not in (existing.get("source_ids") or []) for sid in definition["source_ids"]
                )
                changed_steps |= outcome_changed(existing, saved[key]["content"], saved[key]["key"],
                                                 saved[key]["metadata"]) or (
                    bool(existing) and not self.store._kept(existing) and step_sources_added
                )
            for task_id, task in removed.items():
                # Archiving a step changes nothing it says; its own mark, or none, stays.
                with self.store.write_origin(None):
                    try:
                        self.store._remember(tx, project_id, {"id": task_id, "expected_version": task["version"],
                            "status": "superseded", "metadata": {"plan_archived": True}},
                            list(dict.fromkeys(task["source_ids"] + [source["id"]])), managed_batch=True)
                    except VerdictKept as refusal:
                        raise ConfirmationRefused(kept_step_refusal(
                            task["metadata"].get("step_key") or task["key"], refusal)) from None
            tasks = [saved[key] for key in definitions]
            # All vertices now exist; rebuild batch dependency edges as a final pass.
            for task in tasks:
                self.store._record_graph(tx, task)
            now = utc_now()
            result_plan: dict[str, Any] = {"id": plan_id, "project_id": project_id, "version": old["version"] + 1 if old else 1,
                           "title": title, "goal": goal, "constraints": constraints,
                           "step_ids": [task["id"] for task in tasks], "context_hash": context_hash,
                           "source_ids": list(dict.fromkeys((old.get("source_ids", []) if old else []) + [source["id"]])),
                           "created_at": old["created_at"] if old else now, "updated_at": now}
            # Like a record, a plan an external session ever changed keeps that mark; a native plan has none.
            plan_changed = (not old or changed_steps or bool(removed)
                            or (title, goal, constraints, result_plan["step_ids"])
                            != (old["title"], old["goal"], old["constraints"], old["step_ids"]))
            kept = {key: old[key] for key in ORIGIN_METADATA if old and key in old}
            current_orig = self.store.current_origin()
            if plan_changed and current_orig:
                if str(kept.get("origin_client", "")).startswith("mcp:"):
                    resolved_plan_origin = {**kept, "origin_evidence": ORIGIN_EVIDENCE_DEGRADED}
                elif (
                    current_orig.get("origin_client") == "external"
                    and current_orig.get("origin_history") == "unarchived"
                ):
                    all_anchored = bool(tasks) and all(not degraded_origin(t.get("metadata")) for t in tasks)
                    resolved_plan_origin = {
                        **current_orig,
                        "origin_evidence": ORIGIN_EVIDENCE_ANCHORED if all_anchored else ORIGIN_EVIDENCE_DEGRADED,
                    }
                    if all_anchored and source.get("metadata", {}).get("origin_evidence") != ORIGIN_EVIDENCE_ANCHORED:
                        updated_source_meta = {**source["metadata"], "origin_evidence": ORIGIN_EVIDENCE_ANCHORED}
                        db_update_where(
                            tx,
                            "sources",
                            set_fields={"metadata": updated_source_meta},
                            where={"id": source["id"]},
                        )
                        source["metadata"] = updated_source_meta
                else:
                    resolved_plan_origin = current_orig
                result_plan.update(resolved_plan_origin)
            else:
                result_plan.update(kept)
            if old:
                db_update_where(tx, "plans", set_fields=result_plan, where={"id": plan_id, "version": expected_version})
            else:
                db_insert_document(tx, "plans", result_plan)
            _revision(self.store, tx, result_plan, tasks, "legacy_adoption" if adoption else "save")
            if activate:
                self.activate(project_id, plan_id, root)
            result = {"plan": result_plan, "tasks": tasks, "replayed": False}
            db_insert_document(tx, "plan_requests", {"id": request_id, "project_id": project_id, "key": idempotency_key,
                                                     "payload_hash": payload_hash, "result": result, "created_at": now})
            return result

    def adopt_legacy(
        self,
        project_id: str,
        group: str,
        *,
        plan: dict[str, Any] | None = None,
        idempotency_key: str,
        task_versions: dict[str, int] | None = None,
        worktree: Path | str | None = None,
        activate: bool = False,
    ) -> dict[str, Any]:
        """Explicitly turn an old arbitrary plan_id group into a managed plan."""
        if not isinstance(group, str) or not group.strip():
            raise ValueError("Legacy group must be nonempty text")
        with self.store.transaction() as tx:
            self.store._require_project(tx, project_id)
            tasks = _legacy_tasks(tx, project_id, group)
            if not tasks or any((task.get("metadata") or {}).get("plan_ref") for task in tasks):
                # A repeated adoption request must still replay after membership
                # changed, rather than fail before its idempotency record is read.
                request = db_find_one(tx, "plan_requests", {"id": _digest([project_id, idempotency_key])})
                if request and request.get("result"):
                    original = db_find_one(
                        tx, "sources", {"id": request["result"]["plan"]["source_ids"][-1]}, required=True)
                    if original is None:
                        raise ValueError("Legacy adoption source is missing")
                    payload = json.loads(original["content"])
                    expected_plan = plan or {"title": group}
                    if payload.get("adoption") == group and payload["plan"] == expected_plan and payload["task_versions"] == task_versions and payload["worktree"] == (str(worktree) if worktree is not None else None) and payload["activate"] == activate:
                        return {**deepcopy(request["result"]), "replayed": True}
                raise ValueError("Legacy group is empty or already managed")
            if worktree is not None:
                from cairnmind.terminal.inspector import Inspector
                inspector = Inspector(self.store)
                parsed_scope = inspector._scope(project_id, worktree)
                if any(not inspector._matches(parsed_scope, task) for task in tasks):
                    raise ValueError("Legacy group contains tasks belonging to a different worktree")
            tasks.sort(key=_legacy_order)
            by_id = {task["id"]: dict(task) for task in tasks}
            keys = {task["id"]: task["key"] for task in tasks}
            steps = []
            for task in tasks:
                task_meta = task.get("metadata") or {}
                dependencies = task_meta.get("depends_on", [])
                if any(dependency not in by_id for dependency in dependencies):
                    raise ValueError("Legacy adoption requires all dependency tasks in the same group")
                metadata = {k: deepcopy(v) for k, v in task_meta.items()
                            if k not in _MANAGED_FIELDS | _EVIDENCE_FIELDS | {"state", "depends_on"}}
                steps.append({"id": task["id"], "key": keys[task["id"]], "content": task["content"],
                              "depends_on": [keys[d] for d in dependencies], "metadata": metadata})
            return self._save(project_id, plan or {"title": group}, steps, idempotency_key, None,
                              task_versions, worktree, activate, {"group": group, "tasks": by_id})

    def next_task(
        self,
        project_id: str,
        plan_id: str | None = None,
        worktree: Path | str | None = None,
    ) -> dict[str, Any]:
        with self.store.transaction() as tx:
            root = self._worktree(tx, project_id, worktree)
            if plan_id is None:
                state = db_find_one(tx, "worktree_states", {"id": _digest([project_id, root])})
                if not state or not state.get("active_plan_id"):
                    return {"plan": None, "task": None, "reason": "no_active_plan", "blocked": []}
                plan_id = str(state["active_plan_id"])
            current = self.get(project_id, plan_id)
            tasks, blocked = current["tasks"], []
            by_id = {task["id"]: task for task in tasks}
            available = []
            for task in tasks:
                metadata = task["metadata"]
                if task["status"] == "superseded" or metadata.get("plan_archived") or metadata.get("state", "todo") == "done":
                    continue
                unfinished = [dependency for dependency in metadata.get("depends_on", [])
                              if dependency not in by_id or by_id[dependency]["metadata"].get("state", "todo") != "done"]
                reasons = (["explicitly_blocked"] if metadata.get("state") == "blocked" else [])
                if unfinished:
                    reasons.append("unfinished_dependencies")
                if reasons:
                    blocked.append({"task_id": task["id"], "reasons": reasons, "dependency_ids": unfinished})
                    continue
                available.append(task)
            if available:
                task = available[0]
                metadata = task["metadata"]
                state = metadata.get("state", "todo")
                return {"plan": current["plan"], "task": task,
                        "reason": state if state in {"in_progress", "needs_test", "needs_review"} else "ready", "blocked": blocked}
            return {"plan": current["plan"], "task": None,
                    "reason": "blocked" if blocked else "completed", "blocked": blocked}
