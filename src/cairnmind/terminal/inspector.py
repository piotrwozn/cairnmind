"""Read-only memory projections and explicit, versioned local-user reviews.

Graph nodes are a view over archived evidence and logical entities. Rendering a
message or a historical revision does not promote it to confirmed knowledge.
"""
from __future__ import annotations

import base64
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import uuid4

from cairnmind.agents.agent import source_text
from cairnmind.agents.retrieval import Retriever, public_record, public_source_metadata
from cairnmind.memory.memory_paths import (
    bound_metadata,
    foreign_memory_bindings,
    imported_source_ids,
    memory_bindings,
    record_is_imported,
)
from cairnmind.memory.secret_mask import note_metadata
from cairnmind.memory.sensitivity import record_classes, source_sensitivity
from cairnmind.pal.path_spelling import canonical_disk_path, match_registered_root
from cairnmind.scip.code_graph import CODE_GRAPH_NOT_BUILT, code_graph_pending
from cairnmind.storage import inspector_graph
from cairnmind.storage.sql import clean_row, json_text, unregistered_root, utc_now
from cairnmind.storage.storage_query import (
    asc,
    col,
    db_count,
    db_find,
    db_find_one,
    eq,
    gt,
    is_in,
)

TABLES = {"records", "sources", "plans", "check_runs", "jobs"}
NODE_LIMIT = 2000
EDGE_LIMIT = 5000


class InspectorNotFound(ValueError):
    pass


def _cursor(reader, store):
    from cairnmind.storage.journal import Journal

    return Journal(store).cursor(reader=reader)


def _limit(value, maximum=500):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"Limit must be between 1 and {maximum}")
    return value


def _encode_cursor(value):
    return base64.urlsafe_b64encode(json_text(value).encode()).decode().rstrip("=")


def _decode_cursor(value):
    if not isinstance(value, str) or len(value) > 8192:
        raise ValueError("Invalid inspector page cursor")
    try:
        result = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    except (ValueError, UnicodeError) as exc:
        raise ValueError("Invalid inspector page cursor") from exc
    if not isinstance(result, dict) or not isinstance(result.get("after"), str):
        raise ValueError("Invalid inspector page cursor")
    return result


class Inspector:
    def __init__(self, store):
        self.store = store
        self._held = {}  # the scopes of graph requests at a watermark (inspector_graph.held)

    def _project(self, project):
        from cairnmind.memory.project_removal import ProjectRemoved
        try:
            return self.store.resolve_project(project)
        except ProjectRemoved as exc:
            raise InspectorNotFound(str(exc)) from None  # it says that the project was removed and the way back (#327)
        except ValueError as exc:
            raise InspectorNotFound("Unknown inspector project") from exc

    def _scope(self, project, worktree=None):
        project = self._project(project)
        raw_roots = [row["path"] for row in db_find(
            self.store, "project_roots", {"project_id": project["id"]}, columns=["path"])]
        roots = [canonical_disk_path(path) for path in raw_roots]
        root = None
        if worktree:
            matched = match_registered_root(worktree, raw_roots)
            if matched is None:
                raise ValueError(unregistered_root(Path(worktree).expanduser().resolve(), project))
            root = canonical_disk_path(matched)
        all_b = memory_bindings(self.store, project["id"])
        for_b = foreign_memory_bindings(self.store, project["id"], bindings=all_b, registered_roots=roots) if all_b else []
        imp = imported_source_ids(self.store, project["id"]) if all_b else set()
        return project, root, roots, for_b, all_b, imp

    def _matches(self, scope, row, *, source=False):
        project, root, roots, for_b = scope[:4]
        all_b, imp = scope[4:6] if len(scope) >= 6 else (for_b, set())
        if root is None:
            return True
        is_imp = (
            (isinstance(row.get("id"), str) and row["id"] in imp)
            if source
            else record_is_imported(row, imp)
        ) if all_b else False
        bindings = all_b if is_imp else for_b
        is_file_src = bool(source and row.get("kind") in {"code", "document", "file"})
        metadata = Retriever._prepare_source_scope_metadata(
            row.get("metadata") or {},
            row.get("uri") if source else None,
            file_path=is_file_src,
            roots=roots,
            kind=row.get("kind") if source else None,
        )
        return Retriever._matches_scope(bound_metadata(self.store, project["id"], metadata, bindings=bindings),
            root, roots, file_path=is_file_src)

    @staticmethod
    def _header(row):
        return {key: row.get(key) for key in ("id", "project_id", "uri", "kind", "sha256", "created_at", "is_current")}

    def page(self, collection, project, *, worktree=None, kind=None, status=None, state=None, cursor=None, limit=100):
        if collection == "tasks":
            collection, kind = "records", "task"
        if collection == "checks":
            collection = "check_runs"
        if collection not in TABLES:
            raise ValueError("Unknown inspector collection")
        _limit(limit)
        scope = self._scope(project, worktree)
        pid = scope[0]["id"]
        query_key = hashlib.sha256(json_text([collection, pid, str(scope[1]), kind, status, state]).encode()).hexdigest()
        after = None
        if cursor:
            decoded = _decode_cursor(cursor)
            if decoded.get("query") != query_key:
                raise ValueError("Inspector page cursor belongs to another query")
            after = decoded["after"]
        filters = [eq("project_id", pid)]
        if kind:
            filters.append(eq("kind", kind))
        if status:
            field = "state" if collection == "jobs" else "outcome" if collection == "check_runs" else "status"
            filters.append(eq(field, status))
        if state:
            if collection != "records" or kind != "task":
                raise ValueError("Task state filter requires the task collection")
            filters.append(eq("metadata.state", state))
        with self.store.transaction() as reader:
            # Fetch only identity/scope fields for worktree filtering. Source
            # bodies and arbitrary metadata never enter list projections.
            scope_col = col("metadata.worktree", "worktree") if collection != "check_runs" else col("worktree")
            cols = ["id", "kind", col("metadata.root", "root"), scope_col,
                    col("metadata.worktree_root", "worktree_root"), col("metadata.path", "path")]
            if collection == "records":
                cols.extend(("origin", "source_ids", col("metadata.quote_ref", "quote_ref")))
            elif collection == "sources":
                cols.extend((
                    "uri",
                    col("metadata.relative_path", "relative_path"),
                    col("metadata.evidence_ref", "evidence_ref"),
                    col("metadata.portable_ref", "portable_ref"),
                ))
            elif collection == "check_runs":
                cols.extend(("origin", "source_ids", "profile_source_id"))
            rows = db_find(
                reader,
                collection,
                filters,
                columns=cols,
                order_by=[asc("id")],
            )
            ids = [row["id"] for row in rows if self._matches(scope, {
                "id": row.get("id"),
                "kind": row.get("kind"),
                "uri": row.get("uri"),
                "origin": row.get("origin"),
                "profile_source_id": row.get("profile_source_id"),
                "source_ids": row.get("source_ids"),
                "metadata": {
                    **({} if row.get("quote_ref") is None else {"quote_ref": row.get("quote_ref")}),
                    **{
                        key: row.get(key)
                        for key in ("root", "worktree", "worktree_root", "path", "relative_path", "evidence_ref", "portable_ref")
                        if row.get(key) is not None or key in ("root", "worktree", "worktree_root", "path")
                    },
                },
            }, source=collection == "sources")]
            available = [identifier for identifier in ids if after is None or identifier > after]
            selected = available[:limit]
            source_cols = (
                [
                    "id", "project_id", "uri", "kind", "sha256", "created_at", "is_current",
                    col("metadata.role", "role"),
                    col("metadata.client", "client"),
                    col("metadata.session_id", "session_id"),
                    col("metadata.origin_client", "origin_client"),
                    col("metadata.origin_evidence", "origin_evidence"),
                    col("metadata.origin_history", "origin_history"),
                    col("metadata.source_timestamp", "source_timestamp"),
                    col("metadata.byte_offset", "byte_offset"),
                ]
                if collection == "sources"
                else None
            )
            rows = db_find(
                reader,
                collection,
                [eq("project_id", pid), is_in("id", selected)],
                columns=source_cols,
                order_by=[asc("id")],
            ) if selected else []
            items = []
            for row in rows:
                row = clean_row(row)
                if collection == "records":
                    item = public_record(row, content_limit=1000, metadata_budget=2000)
                    item["project_id"] = pid
                elif collection == "sources":
                    # Derived on read, never stored (#180); the history mark it reads is not listed.
                    item = {**row, "sensitivity": source_sensitivity(row)}
                    item.pop("origin_history", None)
                elif collection == "jobs":
                    item = self.store._public_job(row)
                elif collection == "check_runs":
                    item = {key: row.get(key) for key in ("id", "project_id", "task_id", "profile_id", "worktree",
                        "outcome", "passed", "returncode", "started_at", "ended_at", "origin", "source_ids")}
                else:
                    item = {key: row.get(key) for key in ("id", "project_id", "version", "title", "goal", "step_ids",
                                                        "created_at", "updated_at", "origin_client", "origin_evidence")
                            if key in row or not key.startswith("origin_")}
                items.append(item)
            result = {"items": items, "total": len(ids), "next_cursor": _encode_cursor({"query": query_key,
                "after": selected[-1]}) if len(available) > limit else None, "cursor": _cursor(reader, self.store)}
        if collection == "records":
            # Derived outside the writer lock, like the detail view; the list needs no file bodies.
            from cairnmind.memory.evidence import evidence_states
            states = evidence_states(self.store, pid, rows, quotes=False)
            classes = record_classes(self.store, rows)
            for item in items:
                item["evidence_state"] = states[item["id"]]["evidence_state"]
                item["sensitivity"] = classes[item["id"]]
        return result

    def entity(self, collection, project, identifier, *, worktree=None):
        if collection not in {"plans", "jobs", "check_runs"}:
            raise ValueError("Unknown inspector entity collection")
        scope = self._scope(project, worktree)
        with self.store.transaction() as reader:
            row = db_find_one(reader, collection, {"project_id": scope[0]["id"], "id": identifier})
            if row is not None:
                row = clean_row(row)
            metadata = row.get("metadata", {}) if row else {}
            if row and collection == "check_runs":
                metadata = {**metadata, "worktree": row.get("worktree")}
            if not row or not self._matches(scope, {
                "origin": row.get("origin"),
                "profile_source_id": row.get("profile_source_id"),
                "source_ids": row.get("source_ids"),
                "metadata": metadata,
            }):
                raise InspectorNotFound("Unknown entity in requested scope")
            if collection == "jobs":
                row = self.store._public_job(row, detail=True)
            return {"item": row, "cursor": _cursor(reader, self.store)}

    def plan_revisions(self, project, plan_id, *, cursor=None, limit=100):
        _limit(limit)
        plan = self.entity("plans", project, plan_id)["item"]
        after = 0
        if cursor:
            decoded = _decode_cursor(cursor)
            if decoded.get("plan") != plan_id or decoded.get("project") != plan["project_id"] or not decoded["after"].isdigit():
                raise ValueError("Plan history cursor belongs to another plan")
            after = int(decoded["after"])
        with self.store.transaction() as reader:
            total = db_count(reader, "plan_revisions", {"project_id": plan["project_id"], "plan_id": plan_id})
            rows = db_find(
                reader,
                "plan_revisions",
                [eq("project_id", plan["project_id"]), eq("plan_id", plan_id), gt("version", after)],
                order_by=[asc("version")],
                limit=limit + 1,
            )
            return {"items": [clean_row(row) for row in rows[:limit]], "total": total,
                "next_cursor": _encode_cursor({"plan": plan_id, "project": plan["project_id"], "after": str(rows[limit - 1]["version"])})
                if len(rows) > limit else None, "cursor": _cursor(reader, self.store)}

    def record(self, project, record_id, worktree=None):
        scope = self._scope(project, worktree)
        with self.store.transaction() as reader:
            row = db_find_one(reader, "records", {"id": record_id, "project_id": scope[0]["id"]})
            if row is not None:
                row = clean_row(row)
            if not row or not self._matches(scope, row):
                raise InspectorNotFound("Unknown record in requested scope")
            result: dict[str, Any] = {"record": row, "cursor": _cursor(reader, self.store)}
            if row["status"] == "superseded":
                # The record that replaced it (#222, #239): read here, never stored on this row.
                later = (row.get("metadata") or {}).get("superseded_by")
                if not isinstance(later, str):
                    found = db_find_one(
                        reader,
                        "records",
                        {"project_id": scope[0]["id"], "supersedes": record_id},
                        columns=["id"],
                    )
                    later = found["id"] if found else None
                result["replaced_by"] = later
        # Derived on every read: a source can change without any write to the record.
        from cairnmind.memory.evidence import evidence_states
        result["evidence"] = evidence_states(self.store, scope[0]["id"], [row])[row["id"]]
        result["sensitivity"] = record_classes(self.store, [row])[row["id"]]
        if row["kind"] == "task":
            # A read projection, not the /checks recovery operation. Filesystem
            # capture never holds the shared database writer lock.
            from cairnmind.memory.verification import verification_status

            result["verification"] = verification_status(self.store, row, scope[1])
            result["verification_observed_at"] = utc_now()
        return result

    def revisions(self, project, record_id, *, cursor=None, limit=100, worktree=None):
        _limit(limit)
        current = self.record(project, record_id, worktree)
        pid = current["record"]["project_id"]
        after = 0
        if cursor:
            value = _decode_cursor(cursor)
            if value.get("record") != record_id or value.get("project") != pid or not value["after"].isdigit():
                raise ValueError("Inspector revision cursor belongs to another record")
            after = int(value["after"])
        with self.store.transaction() as reader:
            total = db_count(reader, "record_revisions", {"project_id": pid, "record_id": record_id})
            rows = db_find(
                reader,
                "record_revisions",
                [eq("project_id", pid), eq("record_id", record_id), gt("version", after)],
                order_by=[asc("version")],
                limit=limit + 1,
            )
            return {"items": [clean_row(row) for row in rows[:limit]], "total": total,
                "next_cursor": _encode_cursor({"record": record_id, "project": pid, "after": str(rows[limit - 1]["version"])})
                if len(rows) > limit else None, "cursor": _cursor(reader, self.store)}

    def extraction_stats(self, project):
        """Per extractor version, how automatic extractions fared in review (#193). Read-only."""
        from cairnmind.agents.extraction_stats import extraction_stats
        pid = self._project(project)["id"]
        with self.store.transaction() as reader:
            return {**extraction_stats(reader, pid), "cursor": _cursor(reader, self.store)}

    def source(self, project, source_id, *, view="raw", offset=0, limit=65536, worktree=None):
        if view not in {"raw", "normalized", "metadata"}:
            raise ValueError("Source view must be raw, normalized or metadata")
        _limit(limit, 262144)
        if type(offset) is not int or offset < 0:
            raise ValueError("Source offset must be nonnegative")
        scope = self._scope(project, worktree)
        with self.store.transaction() as reader:
            row = db_find_one(reader, "sources", {"id": source_id, "project_id": scope[0]["id"]})
            if row is not None:
                row = clean_row(row)
            if not row or not self._matches(scope, row, source=True):
                raise InspectorNotFound("Unknown source in requested scope")
            text = row["content"] if view == "raw" else source_text(row) if view == "normalized" else json_text(row["metadata"])
            end = min(len(text), offset + limit)
            return {"source": {**self._header(row), "metadata": public_source_metadata(row.get("metadata"))},
                "view": view, "text": text[offset:end], "offset": offset, "next_offset": end if end < len(text) else None,
                "total_chars": len(text), "truncated": end < len(text), "sensitivity": source_sensitivity(row),
                "cursor": _cursor(reader, self.store)}

    def inbox(self, *, cursor=None, limit=100):
        _limit(limit)
        after = ""
        if cursor:
            decoded = _decode_cursor(cursor)
            if decoded.get("query") != "global-inbox":
                raise ValueError("Inbox cursor belongs to another collection")
            after = decoded["after"]
        with self.store.transaction() as reader:
            total = db_count(reader, "ingestion_inbox")
            rows = db_find(
                reader,
                "ingestion_inbox",
                [gt("id", after)],
                columns=["id", "path", "source_offset", "sha256", "client", "cwd", "reason", "created_at"],
                order_by=[asc("id")],
                limit=limit + 1,
            )
            return {"items": [{**clean_row(row), "project_id": None, "entity_type": "inbox"} for row in rows[:limit]],
                "total": total, "next_cursor": _encode_cursor({"query": "global-inbox", "after": rows[limit - 1]["id"]})
                if len(rows) > limit else None, "cursor": _cursor(reader, self.store)}

    def inbox_source(self, identifier, *, view="raw", offset=0, limit=65536):
        if view not in {"raw", "metadata"}:
            raise ValueError("Inbox view must be raw or metadata")
        _limit(limit, 262144)
        if type(offset) is not int or offset < 0:
            raise ValueError("Source offset must be nonnegative")
        with self.store.transaction() as reader:
            row = db_find_one(reader, "ingestion_inbox", {"id": identifier})
            if row is not None:
                row = clean_row(row)
            if not row:
                raise InspectorNotFound("Unknown unassigned source")
            metadata = {key: value for key, value in row.items() if key not in {"raw", "id"}}
            text = str(row.get("raw", "")) if view == "raw" else json_text(metadata)
            end = min(len(text), offset + limit)
            return {"source": {"id": identifier, "project_id": None, "kind": "unassigned",
                "uri": row.get("path"), "sha256": row.get("sha256"), "created_at": row.get("created_at"),
                "metadata": {key: row.get(key) for key in ("client", "cwd", "reason", "source_offset")}},
                "view": view, "text": text[offset:end], "offset": offset,
                "next_offset": end if end < len(text) else None, "total_chars": len(text),
                "truncated": end < len(text), "cursor": _cursor(reader, self.store)}

    def summary(self, project=None):
        with self.store.transaction() as reader:
            projects = [self._project(project)] if project else self.store.list_projects()
            items, totals = [], Counter()
            for row in projects:
                counts = {}
                for table in ("sources", "records", "record_revisions", "plans", "plan_revisions", "nodes", "edges", "jobs", "check_runs"):
                    counts[table] = db_count(reader, table, {"project_id": row["id"]})
                items.append({"project": row, "counts": counts})
                totals.update(counts)
            if project is None:
                totals["inbox"] = db_count(reader, "ingestion_inbox")
            return {"projects": items, "totals": dict(totals), "cursor": _cursor(reader, self.store)}

    def review(self, project, record_id, action, expected_version, *, expected_plan_version=None, reason=None,
               worktree=None):
        if action not in {"confirm", "dispute"}:
            raise ValueError("Review action must be confirm or dispute")
        if type(expected_version) is not int or expected_version < 1:
            raise ValueError("Review requires the exact record version")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 4000):
            raise ValueError("Review reason must be at most 4000 characters")
        if action == "dispute" and (not reason or not reason.strip()):
            raise ValueError("Disputing a record requires a reason")
        pid = self._project(project)["id"]
        status = "confirmed" if action == "confirm" else "disputed"
        from cairnmind.memory.memory_acts import act_context, definition_fields, review_refused
        # Who, on which worktree's branch and commit (#170, #247): before the writer lock.
        context = act_context(self.store, pid, worktree)
        with self.store.transaction() as reader:
            old = db_find_one(reader, "records", {"id": record_id, "project_id": pid})
            if not old:
                raise InspectorNotFound("Unknown record in requested project")
            old = clean_row(old)
            if old["version"] != expected_version:
                raise ValueError("Review version conflict; read the current record")
            if review_refused(reader, old, status, action):
                # A review that would change nothing (#239): say which, not a version conflict.
                raise ValueError(
                    "A historical version cannot be reviewed." if old["status"] == "superseded" else
                    "Already confirmed by a person here at this version; nothing to do." if status == "confirmed" else
                    "Already disputed at this version; nothing to do.")
            plan_id = old.get("metadata", {}).get("plan_ref") if old["kind"] == "task" else None
            if plan_id:
                current = db_find_one(
                    reader,
                    "plans",
                    {"id": plan_id, "project_id": pid},
                    columns=["version"],
                    required=True,
                )
                if current is None or type(expected_plan_version) is not int or current["version"] != expected_plan_version:
                    raise ValueError("Review plan version conflict; read the current plan")
            audit = {"actor": "local_user", **context, "action": action, "record_id": record_id, "previous_version": expected_version,
                "previous_status": old["status"], "status": status, "reason": (reason or "").strip(), "at": utc_now(),
                "content_sha256": hashlib.sha256(old["content"].encode()).hexdigest(), **definition_fields(old)}
            audit_text = json_text(audit)
            source = self.store.snapshot(
                pid,
                "review://" + str(uuid4()),
                audit_text,
                "manual",
                note_metadata(
                    self.store.settings,
                    audit_text,
                    {"origin": "local_user_review", "role": "user", "record_id": record_id},
                ),
            )
            update = {"id": record_id, "expected_version": expected_version, "status": status,
                      **({"expected_plan_version": expected_plan_version} if plan_id else {})}
            with self.store.person_act("inspector_review", source["id"]):  # The person's act (#177).
                saved = self.store.remember(pid, update, [*old["source_ids"], source["id"]])
            return {"record": saved, "audit_source_id": source["id"], "cursor": _cursor(reader, self.store)}

    def _graph_rows(self, scope):
        """Every row of the project's graph in the worktree's scope: read only when a page cannot be (#450)."""
        pid = scope[0]["id"]
        result = {}
        imp_rec_ids: set[str] = set()
        has_local_b = len(scope) >= 5 and scope[4] != scope[3]
        for table, selected in inspector_graph.FIELDS.items():
            # one list of fields (inspector_graph.FIELDS), read through the backend-neutral query
            columns = [col(*part.split(" AS ")) if " AS " in part else part for part in selected.split(",")]
            if table == "records":
                columns.extend(("origin", "source_ids", col("metadata.quote_ref", "quote_ref")))
            elif table == "nodes":
                columns.append("origin")
            elif table == "record_revisions":
                columns.extend((col("snapshot.origin", "origin"), col("snapshot.source_ids", "source_ids"), col("snapshot.metadata", "snap_meta")))
            rows = db_find(self.store, table, {"project_id": pid}, columns=columns, order_by=[asc("id")])
            kept_rows = []
            for row in rows:
                row_meta = {
                    key: row.get(key)
                    for key in ("root", "worktree", "worktree_root", "path", "relative_path", "evidence_ref", "portable_ref")
                    if row.get(key) is not None
                }
                if table == "records" and row.get("quote_ref") is not None:
                    row_meta["quote_ref"] = row["quote_ref"]
                if table == "record_revisions" and isinstance(row.get("snap_meta"), dict):
                    row_meta = {**row["snap_meta"], **row_meta}
                match_row: dict[str, Any] = {
                    "id": row.get("id"),
                    "kind": row.get("kind"),
                    "uri": row.get("uri"),
                    "origin": row.get("origin"),
                    "source_id": row.get("source_id"),
                    "source_ids": row.get("source_ids"),
                    "metadata": row_meta,
                }
                if (
                    (table == "record_revisions" and row.get("record_id") in imp_rec_ids)
                    or (
                        table == "nodes"
                        and isinstance((nid := row.get("id")), str)
                        and nid.startswith("record:")
                        and nid.removeprefix("record:") in imp_rec_ids
                    )
                ):
                    match_row["origin"] = "portable_import"
                if self._matches(scope, match_row, source=table == "sources"):
                    kept_rows.append(row)
            result[table] = kept_rows
            if table == "records" and has_local_b:
                imp_rec_ids = {
                    r["id"]
                    for r in rows
                    if record_is_imported(
                        {
                            "origin": r.get("origin"),
                            "source_ids": r.get("source_ids"),
                            **({} if r.get("quote_ref") is None else {"metadata": {"quote_ref": r["quote_ref"]}}),
                        },
                        scope[5],
                    )
                }
        if scope[1] is not None:
            source_ids = {row["id"] for row in result["sources"]}
            record_ids = {row["id"] for row in result["records"]}
            result["nodes"] = [
                row
                for row in result["nodes"]
                if not (
                    isinstance((nid := row.get("id")), str)
                    and nid.startswith("record:")
                    and nid.removeprefix("record:") not in record_ids
                )
                and (not row.get("source_id") or row["source_id"] in source_ids)
            ]
            result["edges"] = [row for row in result["edges"] if not row.get("source_id") or row["source_id"] in source_ids]
            result["record_revisions"] = [row for row in result["record_revisions"] if row["record_id"] in record_ids]
        return result

    def graph(self, project=None, *, worktree=None, group=None, limit=NODE_LIMIT, page_cursor=None, _full=False):
        _limit(limit, NODE_LIMIT)
        with self.store.transaction() as reader:
            watermark = _cursor(reader, self.store)
            if project is None:
                summary = self.summary()
                nodes = [{"id": "project:" + row["project"]["id"], "kind": "project", "label": row["project"]["name"],
                          "project_id": row["project"]["id"], "count": row["counts"]["sources"] + row["counts"]["records"],
                          "expandable": True, "counts": row["counts"]} for row in summary["projects"]]
                inbox_group = {"id": "global:inbox", "kind": "group", "entity_type": "inbox_group",
                    "group": "inbox", "label": "Nieprzypisane", "project_id": None,
                    "count": summary["totals"].get("inbox", 0), "expandable": True}
                if group in {"inbox", "global:inbox"}:
                    page = self.inbox(cursor=page_cursor, limit=min(500, max(1, limit - 1)))
                    children = [{"id": "inbox:" + row["id"], "kind": "unassigned", "entity_type": "inbox",
                        "inbox_id": row["id"], "project_id": None, "label": str(row.get("path", row["id"]))[:200],
                        "client": row.get("client"), "reason": row.get("reason")} for row in page["items"]]
                    included_group = [inbox_group] if limit > 1 else []
                    edges = [{"id": "contains:" + row["id"], "from_id": "global:inbox", "to_id": row["id"],
                              "kind": "contains", "structural": True, "project_id": None} for row in children] if included_group else []
                    return {"nodes": [*included_group, *children], "edges": edges, "groups": [inbox_group],
                        "counts": {"inbox": page["total"]}, "truncated": bool(page["next_cursor"]),
                        "next_cursor": page["next_cursor"], "cursor": watermark, "node_budget": limit, "edge_budget": EDGE_LIMIT}
                if inbox_group["count"]:
                    nodes.append(inbox_group)
                return {"nodes": nodes[:limit], "edges": [], "groups": nodes, "counts": summary["totals"],
                        "truncated": len(nodes) > limit, "cursor": watermark, "node_budget": limit, "edge_budget": EDGE_LIMIT}
            scope = self._scope(project, worktree)
            pid = scope[0]["id"]
            warnings = [CODE_GRAPH_NOT_BUILT] if code_graph_pending(scope[0]) else []  # a graph being written is partial (#377)
            query_key = hashlib.sha256(json_text([pid, str(scope[1]), group]).encode()).hexdigest()
            after = None
            if page_cursor:
                decoded = _decode_cursor(page_cursor)
                if decoded.get("query") != query_key:
                    raise ValueError("Graph page cursor belongs to another scope")
                after = decoded["after"]
            held = None if _full else inspector_graph.held(self, scope, watermark)
            paged = held is not None
            if paged:  # the database counts and returns the rows of the page only, the scope's held rows left out (#450)
                counts, bucket_counts, sessions = inspector_graph.totals(self.store, pid, True, held)
                groups = inspector_graph.group_rows(pid, bucket_counts)
                visible_groups = [] if group else groups[:max(1, min(500, limit // 4))]
                selected, more = inspector_graph.select(self.store, pid, group, after, max(0, limit - len(visible_groups)), sessions, held)
                nodes, edges, buckets = inspector_graph.build(pid, inspector_graph.page_rows(self.store, pid, selected, held))
            else:
                rows = self._graph_rows(scope)
                nodes, edges, buckets = inspector_graph.build(pid, rows)
                counts = {table: len(items) for table, items in rows.items()}
                counts.update(display_nodes=len(nodes), display_edges=len(edges))
                groups = inspector_graph.group_rows(pid, Counter(buckets.values()))
            structural = [{"id": "contains:" + identifier, "project_id": pid, "from_id": "group:" + buckets[identifier],
                           "to_id": identifier, "kind": "contains", "structural": True} for identifier in nodes]
            if not paged:
                if _full:
                    return {"nodes": [*groups, *nodes.values()], "edges": [*edges.values(), *structural],
                            "groups": groups, "counts": counts, "warnings": warnings, "cursor": watermark}
                selected = sorted(identifier for identifier in nodes if group is None or buckets[identifier] == group.removeprefix("group:"))
                if after is not None:
                    selected = [identifier for identifier in selected if identifier > after]
                visible_groups = [] if group else groups[:max(1, min(500, limit // 4))]
                remaining, selected = len(selected), selected[:max(0, limit - len(visible_groups))]
                more = remaining > len(selected)
            selected_ids = set(selected)
            visible_edges = [item for item in edges.values() if item["from_id"] in selected_ids and item["to_id"] in selected_ids]
            if not group:
                visible_edges += [item for item in structural if item["to_id"] in selected_ids]
            return {"nodes": [*visible_groups[:limit], *[nodes[identifier] for identifier in selected]],
                "edges": [item for item in visible_edges if not item.get("structural") or
                          item["from_id"] in {row["id"] for row in visible_groups}][:EDGE_LIMIT],
                "groups": groups[:500], "groups_total": len(groups), "counts": counts, "warnings": warnings,
                "truncated": more or len(visible_edges) > EDGE_LIMIT or len(visible_groups) > limit,
                "next_cursor": _encode_cursor({"query": query_key, "after": selected[-1]}) if selected and more else None,
                "cursor": watermark, "node_budget": limit, "edge_budget": EDGE_LIMIT}

    def groups(self, project, *, worktree=None, cursor=None, limit=100):
        _limit(limit)
        with self.store.transaction() as reader:
            scope = self._scope(project, worktree)
            watermark = _cursor(reader, self.store)
            held = inspector_graph.held(self, scope, watermark)
            if held is not None:  # the database sums the groups (#450)
                projection = {"cursor": watermark, "warnings": [CODE_GRAPH_NOT_BUILT] if code_graph_pending(scope[0]) else [],
                              "groups": inspector_graph.group_rows(scope[0]["id"], inspector_graph.totals(self.store, scope[0]["id"], False, held)[1])}
            else:
                projection = self.graph(project, worktree=worktree, _full=True)
        rows = projection["groups"]
        query_key = hashlib.sha256(json_text([project, str(worktree), "groups"]).encode()).hexdigest()
        total = len(rows)
        if cursor:
            decoded = _decode_cursor(cursor)
            if decoded.get("query") != query_key:
                raise ValueError("Group cursor belongs to another scope")
            rows = [row for row in rows if row["id"] > decoded["after"]]
        return {"items": rows[:limit], "total": total, "next_cursor": _encode_cursor({"query": query_key,
                "after": rows[limit - 1]["id"]}) if len(rows) > limit else None, "warnings": projection["warnings"],
                "cursor": projection["cursor"]}

    def _neighbors_page(self, watermark, scope, held, project, node_id, worktree, limit, cursor):
        pid, query_key, after = scope[0]["id"], hashlib.sha256(json_text([project, str(worktree), node_id]).encode()).hexdigest(), None
        if cursor:
            decoded = _decode_cursor(cursor)
            if decoded.get("query") != query_key:
                raise ValueError("Neighbor cursor belongs to another node")
            after = decoded["after"]
        _, buckets, sessions = inspector_graph.totals(self.store, pid, False, held)
        found = inspector_graph.neighbors(self.store, pid, node_id, after, limit, inspector_graph.group_rows(pid, buckets), sessions, held)
        if found is None:
            raise InspectorNotFound("Unknown graph node in requested scope")
        nodes, selected, total, more = found
        return {"nodes": nodes, "edges": selected, "total": total, "truncated": more,
            "next_cursor": _encode_cursor({"query": query_key, "after": selected[-1]["id"]}) if more and selected else None,
            "warnings": [CODE_GRAPH_NOT_BUILT] if code_graph_pending(scope[0]) else [], "cursor": watermark}

    def neighbors(self, project, node_id, *, worktree=None, limit=100, cursor=None):
        _limit(limit, 500)
        with self.store.transaction() as reader:
            scope = self._scope(project, worktree)
            watermark = _cursor(reader, self.store)
            held = inspector_graph.held(self, scope, watermark)
            if held is not None:  # the database returns the node's edges of one page (#450)
                return self._neighbors_page(watermark, scope, held, project, node_id, worktree, limit, cursor)
            projection = self.graph(project, worktree=worktree, _full=True)
        nodes = {row["id"]: row for row in projection["nodes"]}
        if node_id not in nodes:
            raise InspectorNotFound("Unknown graph node in requested scope")
        query_key = hashlib.sha256(json_text([project, str(worktree), node_id]).encode()).hexdigest()
        rows = sorted((row for row in projection["edges"] if node_id in (row["from_id"], row["to_id"])), key=lambda row: row["id"])
        total = len(rows)
        if cursor:
            decoded = _decode_cursor(cursor)
            if decoded.get("query") != query_key:
                raise ValueError("Neighbor cursor belongs to another node")
            rows = [row for row in rows if row["id"] > decoded["after"]]
        selected = rows[:limit]
        ids = {node_id, *[row[key] for row in selected for key in ("from_id", "to_id")]}
        return {"nodes": [nodes[identifier] for identifier in sorted(ids)], "edges": selected, "total": total,
            "truncated": len(rows) > limit, "next_cursor": _encode_cursor({"query": query_key, "after": selected[-1]["id"]})
            if len(rows) > limit else None, "warnings": projection["warnings"], "cursor": projection["cursor"]}
