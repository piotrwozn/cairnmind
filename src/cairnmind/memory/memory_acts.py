"""A person's acts on memory, recorded so that they can travel with published memory (#170).

A review, a conflict decision and a plan confirmation each write an audit source. The audit names who
acted (`git config user.name` of the project, read when the act happens, never at publish time), the
branch and the commit, and hashes exactly what was judged: the text, the kind, key and replaced record,
the quoted passage (#172), and for a task what it asks for.
A published revision is covered only by such an audit, so an agent's later edit is never published as
something a person confirmed. The adoption of an old task group (#305) writes a note of its own.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from uuid import uuid4

from cairnmind.memory.memory_published_format import (
    J,
    audit_covers,
    evidence_hash,
    identity_hash,
    plan_hash,
    row_definition_hash,
    sha256_text,
)
from cairnmind.memory.secret_mask import note_metadata
from cairnmind.pal.path_spelling import match_registered_root
from cairnmind.storage.sql import clean_row, utc_now
from cairnmind.storage.storage_query import db_find, db_find_one, eq, is_null

DETACHED = "detached HEAD"  # Not a branch name: Git forbids the space.


def act_context(store, project_id, worktree=None) -> dict:
    """actor_name, branch and commit of the worktree the act happens in, read-only; each None when Git cannot say.
    No worktree named: the project's only root; with several roots the branch and commit are None, never a
    guess. A folder that is not a registered root is refused."""
    from cairnmind.memory.verification import _git
    from cairnmind.storage.sql import unregistered_root
    rows = db_find(store, "projects", [eq("id", project_id), is_null("removed_at")], columns=("id", "name", "root"))
    root = rows[0].get("root") if rows else None
    if worktree is not None and rows:
        registered = db_find(store, "project_roots", {"project_id": project_id}, columns=("path",))
        root = match_registered_root(worktree, [row["path"] for row in registered])
        if root is None:
            raise ValueError(unregistered_root(Path(worktree).expanduser().resolve(), rows[0]))
    values: dict[str, str | None] = {"actor_name": None, "branch": None, "commit": None}
    if not root:
        return values
    several = worktree is None and len(db_find(store, "project_roots", {"project_id": project_id}, columns=("path",))) > 1
    for name, args in (("actor_name", ("config", "user.name")), ("branch", ("rev-parse", "--abbrev-ref", "HEAD")),
                       ("commit", ("rev-parse", "HEAD"))):
        if several and name != "actor_name":
            continue  # Which worktree the person is in is not known: say so rather than name the root's.
        try:
            value = _git(root, *args).decode("utf-8", "replace").strip()
        except (OSError, ValueError, subprocess.SubprocessError):
            continue  # A missing or slow Git never blocks a person's act.
        values[name] = value[:200] if value else None
    if values["branch"] == "HEAD":
        values["branch"] = DETACHED  # Git prints HEAD for a detached head; it cannot be a branch name.
    return values


def record_identity(record) -> str:
    return identity_hash(record["kind"], record["key"], record.get("supersedes"))


def record_evidence(record):
    """The hash of the passage the record quotes, or None: a published quote must be this one (#172)."""
    return evidence_hash((record.get("metadata") or {}).get("evidence"))


def definition_fields(record) -> dict:
    """What a review hashes besides the text: kind, key and supersedes, the quoted passage, and for a task
    what it asks for."""
    fields = {"identity_sha256": record_identity(record), "evidence_sha256": record_evidence(record)}
    if record["kind"] == "task":
        fields["definition_sha256"] = row_definition_hash(record["content"], record.get("metadata"))
    return fields


def review_refused(tx, record, status, action) -> bool:
    """A review that changes nothing is refused, except confirming a confirmed record no act here covers."""
    return record["status"] == "superseded" or (record["status"] == status and (
        action != "confirm" or covered_by_local_act(tx, record)))


def covered_by_local_act(tx, record) -> bool:
    """Whether a person on this machine covered the record's current version (a review, or a confirmed form).

    For a confirmed record the answer is the store's own mark (#177): a review, a conflict decision, a plan
    confirmation or the workspace form, made here. A field a client can send says nothing, and neither does
    an audit that arrived in a memory package. A command line confirmation is a person's, but it is not an
    act that travels with published memory, so the inspector may still confirm such a record.
    """
    if record["status"] == "confirmed":
        from cairnmind.memory.confirmation import confirmation_of
        mark = confirmation_of(record) or {}
        return mark.get("by") == "person" and mark.get("route") in (
            "inspector_review", "conflict_decision", "confirm_plan", "workspace_form")
    metadata = record.get("metadata") or {}
    definition = row_definition_hash(record["content"], metadata) if record["kind"] == "task" else None
    for source_id in record.get("source_ids") or []:
        source = db_find_one(tx, "sources", {"id": source_id}, columns=("uri", "content", "metadata"))
        if (not source or not str(source.get("uri", "")).startswith("review://")
                or (source.get("metadata") or {}).get("origin") != "local_user_review"):
            continue
        try:
            audit = json.loads(source["content"])
        except ValueError:
            continue
        if audit_covers(audit, record["id"], record["kind"], record["status"], record["content"], definition,
                        record_identity(record)):
            return True
    return False


def confirm(inspector, project, plan_id, expected_plan_version, *, reason=None, worktree=None):
    """The inspector's action: confirm_plan for a project the inspector names."""
    from cairnmind.terminal.inspector import InspectorNotFound
    try:
        return confirm_plan(inspector.store, inspector._project(project)["id"], plan_id, expected_plan_version, reason,
                            worktree)
    except LookupError as exc:
        raise InspectorNotFound(str(exc)) from None


def adopt_group(store, project_id, group, task_versions, *, title=None, worktree=None):
    """A person adopts an old task group into a plan (#305): one act with one audit note.

    Only the inspector route calls it, with the open workspace's key, and it refuses without that proof, so no
    other caller writes a note saying a person adopted a group. `task_versions` are the tasks the person was
    shown, at the versions shown: another set or another version adopts nothing. Every step is proposed until
    the person confirms the plan (the store's rule for a person's act that changes what was confirmed).
    """
    from cairnmind.memory.confirmation import GROUP_CHANGED, ConfirmationRefused, person_source
    from cairnmind.memory.plans import PlanManager, _legacy_tasks
    from cairnmind.terminal.person_proof import PROOF_MISSING, present
    if not present():
        raise ConfirmationRefused(PROOF_MISSING)  # a person's act needs the workspace's key (#305)
    if not isinstance(group, str) or not group.strip():
        raise ValueError("Legacy group must be nonempty text")
    if not isinstance(task_versions, dict) or not task_versions:
        raise ValueError("task_versions must map the tasks shown to their versions")
    context = act_context(store, project_id, worktree)  # Git runs before the writer lock is taken, as in confirm_plan.
    with store.transaction() as tx:
        if {task["id"]: task["version"] for task in _legacy_tasks(tx, project_id, group)} != task_versions:
            raise ValueError(GROUP_CHANGED)
        note = person_source(store, project_id, group, route="inspector_review", action="adopt_plan_group",
                             context=context)
        with store.person_act("inspector_review", note["id"]):
            result = PlanManager(store).adopt_legacy(
                project_id, group, plan={"title": title} if title else None,
                idempotency_key=f"workspace-adopt-{uuid4()}", task_versions=task_versions, worktree=worktree)
    return {**result, "audit_source_id": note["id"]}


def confirm_plan(store, project_id, plan_id, expected_plan_version, reason=None, worktree=None):
    """Confirm a plan's definition and every active step in one transaction, with one audit source."""
    from cairnmind.memory.plans import _tasks
    if type(expected_plan_version) is not int or expected_plan_version < 1:
        raise ValueError("Confirming a plan requires the exact plan version")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 4000):
        raise ValueError("Review reason must be at most 4000 characters")
    context = act_context(store, project_id, worktree)
    with store.transaction() as tx:
        plan = db_find_one(tx, "plans", {"id": plan_id, "project_id": project_id})
        if not plan:
            raise LookupError("Unknown plan in requested project")
        if plan["version"] != expected_plan_version:
            raise ValueError("Review plan version conflict; read the current plan")
        tasks = [task for task in _tasks(tx, project_id, clean_row(plan)) if task["status"] != "superseded"]
        if not tasks:
            raise ValueError("A plan without steps cannot be confirmed")
        core = {"title": plan["title"], "goal": plan["goal"], "constraints": plan["constraints"],
                "steps": [[task["id"], task["metadata"].get("step_key")] for task in tasks]}
        audit = {"action": "confirm_plan", "actor": "local_user", **context, "at": utc_now(), "plan_id": plan_id,
                 "plan_version": plan["version"], "plan_sha256": plan_hash(core), "reason": (reason or "").strip(),
                 "content_sha256": {task["id"]: sha256_text(task["content"]) for task in tasks},
                 "definition_sha256": {task["id"]: row_definition_hash(task["content"], task["metadata"])
                                       for task in tasks},
                 "identity_sha256": {task["id"]: record_identity(task) for task in tasks},
                 "evidence_sha256": {task["id"]: record_evidence(task) for task in tasks}}
        audit_text = J(audit)
        source = store.snapshot(
            project_id,
            "review://" + str(uuid4()),
            audit_text,
            "manual",
            note_metadata(
                store.settings,
                audit_text,
                {"origin": "local_user_review", "role": "user", "plan_id": plan_id},
            ),
        )
        version, saved = plan["version"], []
        for task in tasks:
            # Each step write moves the plan version on (note_task_mutation), so the next one names it.
            with store.person_act("confirm_plan", source["id"]):  # The person's act (#177).
                saved.append(store._remember(
                    tx, project_id, {"id": task["id"], "expected_version": task["version"], "status": "confirmed",
                                     "expected_plan_version": version}, [*task["source_ids"], source["id"]]))
            version += 1
        return {"plan_id": plan_id, "plan_version": version, "tasks": saved, "audit_source_id": source["id"]}
