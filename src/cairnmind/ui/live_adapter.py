"""Live Cairnmind store adapter and Engineer Cockpit endpoints."""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path, PureWindowsPath
from typing import Any
from uuid import uuid4

from fastapi import HTTPException

from cairnmind.memory.confirmation import kept_verdict
from cairnmind.memory.memory_paths import (
    bound_metadata,
    foreign_memory_bindings,
    memory_bindings,
    record_is_imported,
)
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.scip.ignore_rules import IgnoreMatcher
from cairnmind.storage.arcade import ArcadeError
from cairnmind.storage.storage_query import (
    asc,
    db_count,
    db_find,
    db_find_one,
    db_insert_document,
    db_update_where,
    desc,
    eq,
    is_in,
    is_null,
    ne,
)
from cairnmind.storage.store_validation import degraded_origin
from cairnmind.ui.event_bus import UiEventBus
from cairnmind.ui.graph import (
    MAX_CONTEXT_FILE_BYTES,
    _build_graph_from_entities,
    _classify_reason_code,
    _utc_now,
    safe_read_file_context,
)
from cairnmind.ui.live_cockpit_ops import _LiveOpsMixin
from cairnmind.ui.live_cockpit_plans import (
    _effective_bindings_and_imported,
    _LivePlansMixin,
    _project_claim_title,
    _resolve_claim_source_details_with_root,
    _roots_for_target,
    collect_project_roots,
    preferred_claim_root,
)
from cairnmind.ui.schemas import (
    classify_audit_origin,
    classify_record_origin,
    inspect_ui_file,
)

log = logging.getLogger(__name__)

__all__ = ["LiveCockpitMixin", "LiveUiAdapter"]


class LiveCockpitMixin(_LivePlansMixin, _LiveOpsMixin):
    """Adds Phases 1-4 Engineer Cockpit endpoints onto `LiveUiAdapter`."""

    store: Any
    settings: Any
    bus: Any
    read_only: bool = False

    def _resolve_project(self, project_arg: str | None) -> dict[str, Any]:
        raise NotImplementedError

    def _state_rev(self, project_id: str) -> int:
        raise NotImplementedError

    def snapshot(self, project_arg: str | None = None) -> dict[str, Any]:
        raise NotImplementedError

    def _writable_status(self) -> tuple[bool, str | None]:
        if self.read_only:
            return False, "Launched with --read-only safe preview mode."
        if getattr(self.store, "read_only", False):
            return False, "Store is opened in read-only mode."
        not_writer = getattr(self.store, "not_writer", None)
        if not_writer:
            return False, str(not_writer)
        return True, None

    def _require_writable(self) -> None:
        writable, reason = self._writable_status()
        if not writable:
            raise HTTPException(403, reason or "Read-only mode enabled.")

    def _llm_configured(self) -> bool:
        if self.settings is None:
            return False
        try:
            from cairnmind.agents import knowledge_mode

            return bool(knowledge_mode.enabled(self.settings))
        except (ImportError, OSError, ValueError, TypeError, RuntimeError, AttributeError) as exc:
            log.debug("Unable to determine LLM knowledge mode status: %s", exc)
            return False

    def capabilities(self) -> dict[str, Any]:
        writable, reason = self._writable_status()
        return {
            "writable": writable,
            "read_only_reason": reason,
            "ask_available": True,
            "llm_configured": self._llm_configured(),
            "multi_project": True,
            "supported_export_modes": ["team"],
        }


class LiveUiAdapter(LiveCockpitMixin):
    """Projects Cairnmind's Store into Engineer Cockpit contracts."""

    def __init__(
        self,
        store: Any,
        settings: Any,
        bus: UiEventBus,
        default_project: str | None = None,
        *,
        read_only: bool = False,
    ) -> None:
        self.store = store
        self.settings = settings
        self.bus = bus
        self.default_project = default_project
        self.read_only = read_only

    def _resolve_project(self, project_arg: str | None) -> dict[str, Any]:
        selected = project_arg or self.default_project
        if selected:
            try:
                return self.store.resolve_project(selected)
            except ValueError as exc:
                raise HTTPException(404, str(exc)) from None
        row = db_find_one(self.store, "projects", [is_null("removed_at")], order_by=[desc("updated_at"), asc("id")])
        if not row:
            raise HTTPException(404, "No projects registered in Cairnmind store. Run `cairnmind ui --mock` to preview.")
        return row

    def _state_rev(self, project_id: str) -> int:
        from cairnmind.storage.journal import Journal

        try:
            cursor = Journal(self.store).cursor()
            seq = int(cursor.get("seq", 0))
            if seq > 0:
                return seq
        except (ArcadeError, OSError, ValueError, TypeError, RuntimeError, KeyError, AttributeError) as exc:
            log.debug("Journal cursor unavailable; falling back to record count: %s", exc)
        return db_count(self.store, "records", {"project_id": project_id})

    def snapshot(self, project_arg: str | None = None) -> dict[str, Any]:
        from cairnmind.memory.evidence import evidence_states
        from cairnmind.memory.verification import capture_code_state, verification_status

        proj = self._resolve_project(project_arg)
        pid = proj["id"]
        root_path = canonical_disk_path(proj["root"])
        ignore_matcher = IgnoreMatcher(root_path) if root_path.is_dir() else None
        project_roots = collect_project_roots(self.store, pid, root_path, ignore_matcher)
        bindings = memory_bindings(self.store, pid)
        state_rev = self._state_rev(pid)
        now = _utc_now()

        code = {"branch": None, "head": None, "fingerprint": None}
        try:
            code = capture_code_state(self.store, pid, str(root_path))
        except (
            ArcadeError,
            OSError,
            subprocess.SubprocessError,
            ValueError,
            TypeError,
            RuntimeError,
            KeyError,
            AttributeError,
        ) as exc:
            log.debug("Code state capture unavailable for %s: %s", pid, exc)

        # 1. Sessions & OCC sync status
        session_rows = db_find(
            self.store,
            "sessions",
            {"project_id": pid},
            order_by=[desc("updated_at")],
            limit=50,
        )
        ack_ids = sorted({s["ack_id"] for s in session_rows if isinstance(s.get("ack_id"), str) and s["ack_id"]})
        ack_by_id: dict[str, dict[str, Any]] = {}
        if ack_ids:
            ack_by_id = {
                row["id"]: row
                for row in db_find(self.store, "resume_acks", [eq("project_id", pid), is_in("id", ack_ids)])
                if isinstance(row.get("id"), str)
            }
        ack_rows = db_find(
            self.store,
            "resume_acks",
            {"project_id": pid},
            order_by=[desc("created_at")],
            limit=200,
        )
        ack_rows = sorted(
            ack_rows,
            key=lambda r: (
                str(r.get("created_at") or r.get("recorded_at") or ""),
                int(r.get("epoch") or 0),
            ),
            reverse=True,
        )
        latest_ack_by_session: dict[str, dict[str, Any]] = {}
        for row in ack_rows:
            sid = row.get("session_id")
            if isinstance(sid, str) and sid not in latest_ack_by_session:
                latest_ack_by_session[sid] = row

        sessions_out: list[dict[str, Any]] = []
        session_manager: Any = None
        session_code_cache: dict[tuple[str, str], dict[str, Any]] = {}
        real_session_store = hasattr(self.store, "list_records")
        for s in session_rows:
            if s.get("status") == "dropped":
                continue
            sid = s["id"]
            ack = (
                ack_by_id.get(s["ack_id"]) if isinstance(s.get("ack_id"), str) else None
            ) or latest_ack_by_session.get(sid)
            active_pkt = s.get("packet_id") or s.get("active_packet_id")
            acked_pkt = (
                (active_pkt if s.get("ack_id") else None)
                or s.get("acknowledged_packet_id")
                or (ack.get("packet_id") if ack else None)
            )
            synced = bool(active_pkt and acked_pkt and active_pkt == acked_pkt)
            if synced and real_session_store and ("ack_id" in s or "epoch" in s):
                if session_manager is None:
                    from cairnmind.memory.sessions import SessionManager

                    session_manager = SessionManager(self.store, self.settings)
                try:
                    if session_manager._write_refusal(s, None) is not None or session_manager._own_continuity(s):
                        synced = False
                    else:
                        scope_key = (str(s.get("project_id") or pid), str(s.get("worktree") or proj["root"]))
                        if scope_key not in session_code_cache:
                            s_for_code = {**s, "project_id": scope_key[0], "worktree": scope_key[1]}
                            session_code_cache[scope_key] = session_manager._code(s_for_code)
                        session_manager._acknowledged_state(sid, None, session_code_cache[scope_key])
                except (
                    ArcadeError,
                    OSError,
                    ValueError,
                    LookupError,
                    TypeError,
                    RuntimeError,
                    KeyError,
                    AttributeError,
                ):
                    synced = False
            cur_rev = state_rev if synced else max(1, state_rev)
            ack_rev = cur_rev if synced else max(0, cur_rev - 1)
            sessions_out.append({
                "id": sid,
                "client": str(s.get("client") or "external"),
                "worktree": str(s.get("worktree") or proj["root"]),
                "acknowledged_rev": ack_rev,
                "current_state_rev": cur_rev,
                "sync_status": "SYNCED" if synced else "OUTDATED_ACK",
                "packet_id": acked_pkt or active_pkt or "",
                "packet_hash": str((ack or {}).get("packet_hash") or "")[:16],
                "last_seen_at": str(s.get("updated_at") or s.get("created_at") or now),
                "degraded": s.get("client") == "external",
                "dropped": False,
            })

        # 2. Records, Sources & Verbatim Quote Provenance
        all_records = db_find(
            self.store,
            "records",
            [eq("project_id", pid), ne("status", "superseded")],
            order_by=[desc("updated_at")],
            limit=300,
        )
        task_records = [r for r in all_records if r.get("kind") == "task"]
        claim_records = [r for r in all_records if r.get("kind") != "task"]
        states = evidence_states(self.store, pid, all_records, quotes=True) if all_records else {}

        source_ids_set: set[str] = set()
        for r in all_records:
            for sid in r.get("source_ids") or []:
                if isinstance(sid, str):
                    source_ids_set.add(sid)
            rmeta = r.get("metadata")
            if isinstance(rmeta, dict):
                qref = rmeta.get("quote_ref")
                if isinstance(qref, dict) and isinstance(qref.get("source_id"), str) and qref["source_id"]:
                    source_ids_set.add(qref["source_id"])
        source_ids = sorted(source_ids_set)
        source_rows = (
            db_find(
                self.store,
                "sources",
                [is_in("id", source_ids)],
                columns=["id", "uri", "kind", "sha256", "is_current", "metadata"],
            )
            if source_ids
            else []
        )
        sources_by_id = {row["id"]: row for row in source_rows}

        plans = db_find(
            self.store,
            "plans",
            {"project_id": pid},
            order_by=[desc("updated_at")],
            limit=50,
        )
        plans_by_id = {p["id"]: p for p in plans}

        check_runs = db_find(
            self.store,
            "check_runs",
            {"project_id": pid},
            order_by=[desc("ended_at")],
            limit=200,
        )
        checks_by_task: dict[str, list[dict[str, Any]]] = {}
        for chk in check_runs:
            tid = chk.get("task_id")
            if isinstance(tid, str):
                checks_by_task.setdefault(tid, []).append(chk)

        claims_out: list[dict[str, Any]] = []
        claims_by_source_path: dict[str, list[tuple[str, Path | None]]] = {}
        claim_roots_by_id: dict[str, str | None] = {}
        _, imported_ids = _effective_bindings_and_imported(self.store, pid, bindings, None)
        for rec in claim_records:
            st = states.get(rec["id"], {})
            ev_state = st.get("evidence_state", "unverified")
            raw_meta = rec.get("metadata")
            meta = raw_meta if isinstance(raw_meta, dict) else {}
            quote = str(meta.get("evidence") or "")
            (
                rel_path,
                line_start,
                line_end,
                recorded_sha,
                disk_sha,
                disk_status,
                disk_quote_survives,
                matched_root,
            ) = _resolve_claim_source_details_with_root(
                self.store,
                pid,
                rec,
                sources_by_id,
                root_path,
                bindings=bindings,
                ignore_matcher=ignore_matcher,
                project_roots=project_roots,
                imported_ids=imported_ids,
            )

            raw_quote_survives = st.get("quote_survives")
            quote_survives = disk_quote_survives if disk_quote_survives is not None else raw_quote_survives
            if disk_status == "not_found":
                prov_status = "STALE"
                drift_kind = "FILE_MISSING"
            elif disk_status in {"too_large", "io_error", "blocked"}:
                prov_status = "UNVERIFIED"
                drift_kind = "MATCH"
            elif quote_survives is False:
                prov_status = "STALE"
                drift_kind = "QUOTE_MUTATED"
            elif ev_state in {"evidence_replaced", "orphaned"} or (disk_sha and recorded_sha and disk_sha != recorded_sha):
                prov_status = "STALE"
                drift_kind = "FILE_DRIFT_QUOTE_INTACT" if quote_survives is not False else "QUOTE_MUTATED"
            elif ev_state == "anchored" and (
                disk_status == "no_file"
                or (disk_status == "ok" and disk_sha and (not recorded_sha or disk_sha == recorded_sha))
            ):
                prov_status = "VERIFIED"
                drift_kind = "MATCH"
            else:
                prov_status = "UNVERIFIED"
                drift_kind = "MATCH"

            claims_out.append({
                "id": rec["id"],
                "kind": str(rec.get("kind") or "fact"),
                "key": str(rec.get("key") or rec["id"]),
                "title": _project_claim_title(rec, meta),
                "content": str(rec.get("content") or ""),
                "status": str(rec.get("status") or "proposed"),
                "provenance_status": prov_status,
                "source_path": rel_path,
                "line_start": line_start,
                "line_end": line_end,
                "verbatim_quote": quote,
                "recorded_sha256": recorded_sha,
                "current_disk_sha256": disk_sha,
                "quote_survives": quote_survives,
                "drift_kind": drift_kind,
                "updated_at": str(rec.get("updated_at") or rec.get("created_at") or now),
                "task_ids": [],
                "version": int(rec.get("version") or 1),
                "origin": classify_record_origin(rec, provenance_status=prov_status),
            })
            claim_roots_by_id[rec["id"]] = str(matched_root) if matched_root is not None else None
            if rel_path:
                claims_by_source_path.setdefault(rel_path, []).append((rec["id"], matched_root))

        # 3. Tasks & Test Gates
        registered_root_set = {r for r, _ in project_roots}
        foreign_bindings = foreign_memory_bindings(
            self.store, pid, bindings=bindings, registered_roots=registered_root_set
        )
        wt_states = db_find(self.store, "worktree_states", {"project_id": pid})
        active_wt_by_plan: dict[str, list[Path]] = {}
        for ws in wt_states:
            apid = ws.get("active_plan_id")
            raw_ws_wt = ws.get("worktree")
            if isinstance(apid, str) and apid and isinstance(raw_ws_wt, str) and raw_ws_wt.strip() and "\x00" not in raw_ws_wt:
                win_ws = PureWindowsPath(raw_ws_wt)
                if not Path(raw_ws_wt).is_absolute() and (win_ws.is_absolute() or bool(win_ws.drive) or bool(win_ws.root)):
                    continue
                ws_canon = canonical_disk_path(raw_ws_wt)
                if ws_canon in registered_root_set and ws_canon not in active_wt_by_plan.get(apid, ()):
                    active_wt_by_plan.setdefault(apid, []).append(ws_canon)

        def _reg_root_if_local(raw_val: Any) -> Path | None:
            if not isinstance(raw_val, str) or not raw_val.strip() or "\x00" in raw_val:
                return None
            win_val = PureWindowsPath(raw_val)
            if not Path(raw_val).is_absolute() and (win_val.is_absolute() or bool(win_val.drive) or bool(win_val.root)):
                return None
            cand = canonical_disk_path(raw_val)
            return cand if cand in registered_root_set else None

        tasks_out: list[dict[str, Any]] = []
        for task in task_records:
            raw_meta = task.get("metadata")
            meta = raw_meta if isinstance(raw_meta, dict) else {}
            plan_id = meta.get("plan_ref") or ""
            plan = plans_by_id.get(plan_id)
            task_is_imp = record_is_imported(task, imported_ids)
            t_bindings = bindings if task_is_imp else foreign_bindings

            raw_explicit_fields = [meta.get(f) for f in ("root", "worktree", "worktree_root")]
            has_raw_task_wt = any(isinstance(v, str) and v.strip() for v in raw_explicit_fields)
            explicit_canon: Path | None = None
            unregistered_explicit = False
            if has_raw_task_wt:
                mapped_tmeta = (
                    bound_metadata(
                        self.store,
                        pid,
                        {"root": meta.get("root"), "worktree": meta.get("worktree"), "worktree_root": meta.get("worktree_root")},
                        bindings=t_bindings,
                    )
                    if t_bindings
                    else meta
                )
                for f in ("root", "worktree", "worktree_root"):
                    fval = mapped_tmeta.get(f)
                    if isinstance(fval, str) and fval.strip():
                        cand = _reg_root_if_local(fval)
                        if cand is not None:
                            explicit_canon = cand
                            break
                        unregistered_explicit = True
                        break
            else:
                plan_wts = active_wt_by_plan.get(plan_id, [])
                if len(plan_wts) == 1:
                    explicit_canon = plan_wts[0]

            scoped_checks: list[tuple[dict[str, Any], Path | None]] = []
            if not unregistered_explicit:
                for chk in checks_by_task.get(task["id"], []):
                    raw_wt = chk.get("worktree")
                    if isinstance(raw_wt, str) and raw_wt.strip():
                        chk_bindings = (
                            bindings
                            if chk.get("origin") == "portable_import" or task_is_imp
                            else foreign_bindings
                        )
                        mapped_chk_wt = (
                            str(bound_metadata(self.store, pid, {"worktree": raw_wt}, bindings=chk_bindings).get("worktree") or raw_wt).strip()
                            if chk_bindings
                            else raw_wt.strip()
                        )
                        chk_canon = _reg_root_if_local(mapped_chk_wt)
                        if chk_canon is None:
                            continue
                        if explicit_canon is not None and chk_canon != explicit_canon:
                            continue
                        scoped_checks.append((chk, chk_canon))
                    else:
                        if explicit_canon is not None:
                            if len(project_roots) == 1 and explicit_canon == canonical_disk_path(root_path):
                                scoped_checks.append((chk, None))
                        elif len(project_roots) == 1:
                            scoped_checks.append((chk, None))

            latest_check, latest_chk_canon = scoped_checks[0] if scoped_checks else (None, None)
            check_root = str(explicit_canon or latest_chk_canon or root_path)
            ver = None
            if not unregistered_explicit:
                try:
                    ver = verification_status(self.store, task, check_root)
                except (
                    ArcadeError,
                    OSError,
                    subprocess.SubprocessError,
                    ValueError,
                    TypeError,
                    RuntimeError,
                    KeyError,
                    AttributeError,
                ) as exc:
                    log.debug("Verification status unavailable for task %s: %s", task["id"], exc)

            gate_status = "MISSING"
            profile_name = (meta.get("required_profiles") or ["default"])[0]
            sha_short = None
            run_id = None
            ran_at = None
            if latest_check:
                profile_name = str(latest_check.get("profile_id") or profile_name)
                run_id = latest_check.get("id")
                ran_at = latest_check.get("ended_at")
                fp_val = str(latest_check.get("profile_hash") or latest_check.get("task_definition_hash") or "")
                sha_short = fp_val[:7] if fp_val else None
                ver_status = ver.get("status") if isinstance(ver, dict) else None
                is_fresh = bool(
                    isinstance(ver, dict)
                    and ver.get("stale") is not True
                    and (ver_status == "fresh" if ver_status is not None else ver.get("stale") is False)
                )
                if latest_check.get("passed") is not True:
                    gate_status = "FAIL"
                elif not is_fresh:
                    gate_status = "STALE_CODE"
                else:
                    gate_status = "PASS"

            # Link claims touching overlapping scope/source paths (isolated by explicit worktree when multi-root)
            scope_paths = [str(p) for p in (meta.get("scope") or []) if isinstance(p, str)]
            eff_task_wt = explicit_canon or latest_chk_canon
            task_wt: Any = eff_task_wt if (len(project_roots) > 1 and eff_task_wt is not None) else None
            linked_claims: list[str] = []
            if not unregistered_explicit:
                for path_key, entries in claims_by_source_path.items():
                    if any(path_key == sp or path_key.startswith(sp.rstrip("/") + "/") for sp in scope_paths):
                        for cid, croot in entries:
                            if task_wt is None or croot is None or croot == task_wt:
                                linked_claims.append(cid)
            if not linked_claims:
                st = states.get(task["id"], {})
                task_ev_state = st.get("evidence_state")
                ev_total = max(1, len(task.get("source_ids") or []))
                ev_verified = ev_total if task_ev_state == "anchored" else 0
                has_stale = task_ev_state in {"evidence_replaced", "orphaned"}
            else:
                ev_total = len(linked_claims)
                claim_map = {c["id"]: c for c in claims_out}
                ev_verified = sum(1 for cid in linked_claims if claim_map[cid]["provenance_status"] == "VERIFIED")
                has_stale = any(claim_map[cid]["provenance_status"] == "STALE" for cid in linked_claims)
                for cid in linked_claims:
                    claim_map[cid]["task_ids"].append(task["id"])

            if ev_total > 0 and ev_verified == ev_total:
                ev_status = "VERIFIED"
            elif has_stale:
                ev_status = "STALE"
            else:
                ev_status = "UNVERIFIED"
            tasks_out.append({
                "id": task["id"],
                "step_key": str(meta.get("step_key") or task.get("key") or task["id"]),
                "title": str(task.get("content") or "")[:160],
                "plan_id": str(plan_id),
                "plan_title": str(plan.get("title") if plan else "Standalone Tasks"),
                "status": str(task.get("status") or "proposed"),
                "state": str(meta.get("state") or "todo"),
                "version": int(task.get("version") or 1),
                "evidence_verified": ev_verified,
                "evidence_total": ev_total,
                "evidence_status": ev_status,
                "test_gate": {
                    "profile_name": profile_name,
                    "status": gate_status,
                    "sha256_short": sha_short,
                    "run_id": run_id,
                    "ran_at": ran_at,
                },
                "updated_at": str(task.get("updated_at") or task.get("created_at") or now),
                "claim_ids": linked_claims,
                "source_paths": scope_paths,
                "depends_on": list(meta.get("depends_on") or []),
                "acceptance_criteria": list(meta.get("acceptance_criteria") or []),
                "origin": classify_record_origin(task, provenance_status=ev_status),
                "external_ref": meta.get("external_ref"),
            })

        # 4. Graph (4 deterministic columns)
        graph = _build_graph_from_entities(
            claims_out,
            tasks_out,
            primary_root=str(root_path),
            claim_roots=claim_roots_by_id,
        )

        # 5. Audit log (in-memory MCP bus + stored session_events)
        audit_entries = list(self.bus.recent_audit(100, project_id=pid))
        if len(audit_entries) < 50:
            sess_events = db_find(
                self.store,
                "session_events",
                {"project_id": pid},
                order_by=[desc("created_at"), desc("recorded_at")],
                limit=50,
            )
            seen_ids = {e["id"] for e in audit_entries}
            for ev in sess_events:
                eid = str(ev.get("id") or f"sev-{uuid4().hex[:8]}")
                if eid in seen_ids:
                    continue
                kind = str(ev.get("kind") or ev.get("hook_event_name") or "session_event")
                rejected = "refus" in kind or "reject" in kind or "stale" in kind
                msg = str(ev.get("detail") or ev.get("message") or ev.get("reason") or kind)
                audit_entries.append({
                    "id": eid,
                    "timestamp": str(ev.get("created_at") or ev.get("recorded_at") or now),
                    "session_id": str(ev.get("session_id") or "local"),
                    "client": str(ev.get("client") or "mcp"),
                    "mcp_tool": kind,
                    "verdict": "REJECTED" if rejected else "ACCEPTED",
                    "reason_code": _classify_reason_code(msg) if rejected else "OK",
                    "message": msg,
                    "target_id": ev.get("session_id"),
                    "arguments": ev.get("payload") if isinstance(ev.get("payload"), dict) else {"kind": kind},
                    "violation_detail": {"rule": _classify_reason_code(msg) if rejected else "OK", "raw": ev},
                    "origin": classify_audit_origin({"client": ev.get("client") or "mcp", "message": msg}),
                })
        for entry in audit_entries:
            entry.setdefault("origin", classify_audit_origin(entry))
        audit_entries.sort(key=lambda row: str(row.get("timestamp") or ""), reverse=True)

        plans_out = self._project_plans(
            pid,
            root_path,
            tasks_out,
            ignore_matcher=ignore_matcher,
            plan_rows=plans,
            project_roots=project_roots,
        )
        # Approved means a person confirmed every current step (confirm_plan); adding a new unconfirmed step
        # invalidates plan approval until re-confirmed, and step_ids guard against limit=300 truncation.
        tasks_by_plan_ref: dict[str, list[dict[str, Any]]] = {}
        confirmed_task_ids: set[str] = set()
        for t in task_records:
            pref = (t.get("metadata") or {}).get("plan_ref")
            if isinstance(pref, str) and pref:
                tasks_by_plan_ref.setdefault(pref, []).append(t)
            if (
                kept_verdict(t)
                and ((t.get("metadata") or {}).get("confirmation") or {}).get("route") == "confirm_plan"
                and not degraded_origin(t.get("metadata"))
            ):
                confirmed_task_ids.add(t["id"])
        approved = {
            pref
            for pref, ptasks in tasks_by_plan_ref.items()
            if ptasks
            and all(t["id"] in confirmed_task_ids for t in ptasks)
            and set((plans_by_id.get(pref) or {}).get("step_ids") or ()).issubset(confirmed_task_ids)
        }
        for plan in plans_out:
            plan["confirmed"] = plan["id"] in approved
        active_plan = next((p for p in plans_out if p["status"] == "active" and p["id"] in approved), None)
        drifted_files = {c["source_path"] for c in claims_out if c["provenance_status"] != "VERIFIED" and c["source_path"]}
        stale_tests = sum(1 for t in tasks_out if t["test_gate"]["status"] != "PASS")
        pending_decisions = sum(1 for c in claims_out if c["status"] == "proposed")

        return {
            "project": {
                "id": pid,
                "name": str(proj.get("name") or pid),
                "root": str(root_path),
                "branch": code.get("branch"),
                "head": (code.get("head") or "")[:12] or None,
                "fingerprint": code.get("fingerprint"),
                "mode": "live",
            },
            "capabilities": self.capabilities(),
            "state_rev": state_rev,
            "updated_at": now,
            "sessions": sessions_out,
            "plans": plans_out,
            "tasks": tasks_out,
            "claims": claims_out,
            "graph": graph,
            "audit_log": audit_entries[:100],
            "drift_summary": {
                "drifted_files_count": len(drifted_files),
                "stale_tests_count": stale_tests,
                "pending_decisions_count": pending_decisions,
                "last_approved_plan_id": active_plan["id"] if active_plan else None,
                "last_approved_plan_version": active_plan["version"] if active_plan else None,
            },
        }

    def file_context(
        self,
        path: str,
        line_start: int,
        line_end: int,
        project_arg: str | None = None,
        *,
        claim_id: str | None = None,
    ) -> dict[str, Any]:
        from cairnmind.memory.secret_mask import Masker, ingest_masker

        proj = self._resolve_project(project_arg)
        pid = proj["id"]
        try:
            masker = ingest_masker(self.settings) if self.settings is not None else Masker()
        except ValueError:
            raise HTTPException(503, "The saved secrets cannot be read, so no file text is shown.") from None
        root_path = canonical_disk_path(proj["root"])
        ignore_matcher = IgnoreMatcher(root_path) if root_path.is_dir() else None
        project_roots = collect_project_roots(self.store, pid, root_path, ignore_matcher)
        pref_root: str | None = None
        if isinstance(claim_id, str) and claim_id.strip():
            rec = db_find_one(self.store, "records", {"id": claim_id.strip(), "project_id": pid})
            if rec is not None:
                pref_root = preferred_claim_root(self.store, pid, rec)
        candidates = _roots_for_target(project_roots, path, preferred_root=pref_root)
        saw_missing_file = False
        saw_ignored_missing = False
        for cand_root, cand_ignore in candidates:
            status, _, _ = inspect_ui_file(
                cand_root,
                path,
                max_bytes=MAX_CONTEXT_FILE_BYTES,
                ignore_matcher=cand_ignore,
                allow_in_root_absolute=False,
                distinct_ignored_missing=True,
            )
            if status == "bad_request":
                if not isinstance(path, str) or not path.strip():
                    raise HTTPException(400, "path is required")
                raise HTTPException(400, "Invalid path")
            if status == "forbidden":
                raise HTTPException(
                    403,
                    "This file is private to the project (secret file, excluded, ignored, outside root, or a link) and is not shown.",
                )
            if status == "ignored_missing":
                saw_ignored_missing = True
                continue
            if status == "too_large":
                raise HTTPException(413, "File exceeds 1 MiB inspection limit")
            if status == "io_error":
                raise HTTPException(500, "Cannot read file")
            if status == "ok":
                return safe_read_file_context(
                    cand_root, path, line_start=line_start, line_end=line_end, masker=masker
                )
            if status == "not_found":
                saw_missing_file = True
        if saw_missing_file:
            normalized = path.replace("\\", "/").strip()
            raise HTTPException(404, f"File not found: {normalized}")
        if saw_ignored_missing:
            raise HTTPException(
                403,
                "This file is private to the project (secret file, excluded, ignored, outside root, or a link) and is not shown.",
            )
        raise HTTPException(404, "Repository root does not exist")

    def reverify(self, project_arg: str | None = None) -> dict[str, Any]:
        from cairnmind.scip.ingest import index_project_if_changed

        self._require_writable()
        proj = self._resolve_project(project_arg)
        pid = proj["id"]
        try:
            index_project_if_changed(self.store, pid)
        except (
            ArcadeError,
            OSError,
            subprocess.SubprocessError,
            ValueError,
            TypeError,
            RuntimeError,
            KeyError,
            AttributeError,
        ) as exc:
            log.debug("Re-index during reverify failed for %s: %s", pid, exc)
        snap = self.snapshot(pid)
        stale = [c["id"] for c in snap["claims"] if c["provenance_status"] == "STALE"]
        verified = [c["id"] for c in snap["claims"] if c["provenance_status"] == "VERIFIED"]
        now = _utc_now()
        if stale:
            self.bus.publish(
                "evidence.stale",
                {
                    "state_rev": snap["state_rev"],
                    "claim_ids": stale,
                    "message": f"{len(stale)} stale claims detected during fingerprint re-verification.",
                },
                project_id=pid,
            )
        self.bus.publish(
            "state.updated",
            {
                "state_rev": snap["state_rev"],
                "reason": "reverify",
                "stale_claims": len(stale),
            },
            project_id=pid,
        )
        return {
            "ok": True,
            "state_rev": snap["state_rev"],
            "checked_files": len({c["source_path"] for c in snap["claims"] if c["source_path"]}),
            "stale_claims": len(stale),
            "verified_claims": len(verified),
            "timestamp": now,
        }

    def drop_session(self, session_id: str, project_arg: str | None = None) -> dict[str, Any]:
        self._require_writable()
        proj = self._resolve_project(project_arg)
        pid = proj["id"]
        row = db_find_one(self.store, "sessions", {"id": session_id, "project_id": pid})
        if not row:
            raise HTTPException(404, f"Active session not found: {session_id}")
        now = _utc_now()
        with self.store.transaction() as tx:
            updated = {
                **{k: v for k, v in row.items() if not k.startswith("@")},
                "status": "dropped",
                "packet_id": None,
                "ack_id": None,
                "active_packet_id": None,
                "acknowledged_packet_id": None,
                "epoch": int(row.get("epoch") or 0) + 1,
                "updated_at": now,
            }
            db_update_where(tx, "sessions", set_fields=updated, where={"id": session_id})
            db_insert_document(tx, "session_events", {
                "id": str(uuid4()),
                "project_id": pid,
                "session_id": session_id,
                "kind": "session_dropped_ui",
                "detail": "Emergency session lock drop from Cairnmind UI",
                "created_at": now,
                "recorded_at": now,
            })
        rev = self._state_rev(pid)
        self.bus.record_audit(
            {
                "session_id": session_id,
                "client": str(row.get("client") or "mcp"),
                "mcp_tool": "session.drop",
                "verdict": "ACCEPTED",
                "reason_code": "OK",
                "message": f"Dropped session lock {session_id} via UI.",
                "target_id": session_id,
                "arguments": {"session_id": session_id},
                "violation_detail": {"rule": "OK", "state_rev": rev},
            },
            project_id=pid,
        )
        self.bus.publish(
            "state.updated",
            {"state_rev": rev, "reason": "session_dropped", "session_id": session_id},
            project_id=pid,
        )
        return {"ok": True, "session_id": session_id, "dropped": True, "state_rev": rev, "timestamp": now}
