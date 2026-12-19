"""Domain-grouped FastAPI route registrations for the local Cairnmind HTTP service."""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlparse

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from cairnmind import __version__
from cairnmind.cli_cmds.service_version import instance_id
from cairnmind.config import SERVICE_NAMES, Settings, env_value
from cairnmind.mcp.service_models import (
    AgentArchiveBody,
    AskBody,
    BackgroundInferenceBody,
    CheckpointBody,
    FindingBody,
    ImportBody,
    JobRetryBody,
    MemoryCarrierBody,
    MemoryHealBody,
    MemoryImportBody,
    MemoryImportCommitBody,
    MemoryImportPublishedBody,
    MemoryInspectBody,
    MemoryPreviewBody,
    MemoryPublishBody,
    MemorySettingsBody,
    MemorySnapshotExportBody,
    PlanActivateBody,
    PlanNextBody,
    PlanSaveBody,
    ProjectBody,
    RegisterProjectBody,
    RememberBody,
    SessionAckBody,
    SessionContextBody,
    SessionPrepareBody,
)
from cairnmind.mcp.service_workers import ServiceContext
from cairnmind.pal.path_spelling import canonical_disk_path, match_registered_root, same_path
from cairnmind.storage.domain_types import (
    CheckRunRecord,
    MemoryRecord,
    ProjectRecord,
    TaskRecord,
)
from cairnmind.storage.storage_query import asc, db_find, db_find_one, desc, eq, is_in
from cairnmind.terminal import person_proof

log = logging.getLogger(__name__)


class _MemoryWriteAuthorizer:
    """Callable authorization guard with a ``refresh()`` hook run outside DB transactions."""

    def __init__(
        self,
        ctx: ServiceContext,
        pid: str,
        requested: str | None,
        session_id: str,
        packet_id: str | None,
        code: Any,
    ) -> None:
        self._ctx = ctx
        self._pid = pid
        self._requested = requested
        self._session_id = session_id
        self._packet_id = packet_id
        self._code = code

    def __call__(self) -> str | None:
        self._ctx.sessions.require_ack(self._session_id, self._packet_id, self._code)
        session = db_find_one(
            self._ctx.store, "sessions", {"id": self._session_id}, columns=["project_id", "worktree", "status"]
        )
        if not session or session["project_id"] != self._pid:
            raise ValueError("resume_required: memory belongs to another project")
        if session.get("status") == "dropped":
            raise ValueError(f"session_dropped: session {self._session_id} was dropped; start a new session")
        return selected_memory_scope(self._pid, self._requested, session["worktree"])

    def refresh(self) -> None:
        if getattr(self._ctx.store._local, "transaction", None) is None:  # inside one, keep the earlier capture
            self._code = self._ctx.sessions.code_scope(self._session_id, self._packet_id)


def make_auth_dependency(ctx: ServiceContext) -> list[Any]:
    async def authorize(authorization: str | None = Header(default=None)) -> None:
        expected = f"Bearer {ctx.settings.token}"
        if not authorization or not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="Invalid local service token")

    return [Depends(authorize)]


def resolve_project(ctx: ServiceContext, identifier: str) -> ProjectRecord:
    try:
        return cast(ProjectRecord, ctx.store.resolve_project(identifier))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def enforce_external_project_scope(ctx: ServiceContext, pid: str, external_project: str | None) -> None:
    """Reject cross-project pre-session reads from an external MCP bridge bound to another project."""
    if not external_project or not external_project.strip():
        return
    bound = resolve_project(ctx, unquote(external_project.strip()))
    if bound["id"] != pid:
        raise HTTPException(status_code=403, detail="Requested read project differs from session scope")


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _parse_host_header(raw: str) -> str | None:
    text = raw.strip().lower()
    if not text or any(ch.isspace() or ch in "@/?#\\" for ch in text):
        return None
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            return None
        host = text[1:end]
        rest = text[end + 1:]
        if rest:
            if not rest.startswith(":") or not rest[1:].isascii() or not rest[1:].isdigit():
                return None
            port = int(rest[1:])
            if not 1 <= port <= 65535:
                return None
        return host
    if ":" in text:
        host, port_str = text.split(":", 1)
        if ":" in port_str or not port_str.isascii() or not port_str.isdigit():
            return None
        port = int(port_str)
        if not 1 <= port <= 65535:
            return None
        return host
    return text


def _is_allowed_service_host(request: Request, configured_host: str) -> bool:
    hosts = request.headers.getlist("host")
    if len(hosts) != 1:
        return False
    host = _parse_host_header(hosts[0])
    if not host:
        return False
    allowed = set(_LOOPBACK_HOSTS)
    if configured_host:
        allowed.add(configured_host)
    if host in allowed:
        return True
    return bool(host == "testserver" and request.client is not None and request.client.host == "testclient")


def _is_allowed_service_origin(request: Request, configured_host: str) -> bool:
    for sec_fetch in request.headers.getlist("sec-fetch-site"):
        if any(part.strip().lower() == "cross-site" for part in sec_fetch.split(",")):
            return False
    origins = request.headers.getlist("origin")
    if not origins:
        return True
    if len(origins) != 1:
        return False
    raw = origins[0].strip()
    if not raw or raw.lower() == "null":
        return False
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return False
    origin_host = (parsed.hostname or "").strip("[]").lower()
    allowed = set(_LOOPBACK_HOSTS)
    if configured_host:
        allowed.add(configured_host)
    return origin_host in allowed


def write_scoped[T](
    ctx: ServiceContext,
    pid: str,
    session_id: str | None,
    packet_id: str | None,
    operation: Callable[[str | None], T],
    *,
    before_tx: Callable[[str | None], AbstractContextManager[Any]] | None = None,
) -> T:
    """Session validation and the resulting mutation share one writer transaction.

    The worktree's code state is hashed before that transaction begins: inside it, a slow worktree let
    ArcadeDB expire the transaction (#255).
    """
    from cairnmind.memory.sessions import session_write_mark

    code = None
    preflight_cm: AbstractContextManager[Any] = nullcontext()
    if session_id:
        from cairnmind.memory.integrations import drain_hook_spool

        drain_hook_spool(ctx.settings, ctx.store)
        code = ctx.sessions.code_scope(session_id, packet_id)
        scope_pair = code.get("scope") if "error" not in code else None
        if before_tx is not None and scope_pair is not None and scope_pair[0] == pid:
            preflight_cm = before_tx(scope_pair[1])
    elif before_tx is not None:
        preflight_cm = before_tx(None)
    with preflight_cm, ctx.store.transaction():
        scope, mark = None, None
        if session_id:
            ctx.sessions.require_ack(session_id, packet_id, code)
            scope, mark = session_write_mark(ctx.store, pid, session_id)
        # A write that names a session is never a person's act (#177), whatever the session's client.
        with ctx.store.write_origin(mark), ctx.store.session_write(session_id):
            return operation(scope)


def with_dropped(ctx: ServiceContext, result: MemoryRecord | dict[str, Any]) -> dict[str, Any]:
    """A copy of a write's result for the answer only (#325): the metadata keys the version before it held
    and this one does not (reported proof, criteria links, an external checkpoint's fields). Read from the
    immutable revision before, so the store's result, and everything stored from it, stays as it was.
    """
    if result.get("version", 1) < 2:
        return dict(result)
    prev = db_find_one(
        ctx.store,
        "record_revisions",
        {"id": f"{result['id']}:{result['version'] - 1}"},
        columns=["snapshot"],
    )
    held = ((prev.get("snapshot") or {}).get("metadata") or {}) if prev else {}
    dropped = sorted(name for name in held if name not in (result.get("metadata") or {}))
    return {**result, "metadata_dropped": dropped} if dropped else dict(result)


def read_scope(
    ctx: ServiceContext,
    pid: str,
    requested: str | None,
    session_id: str | None = None,
) -> str | None:
    if session_id:
        session = db_find_one(
            ctx.store, "sessions", {"id": session_id}, columns=["project_id", "worktree", "status"]
        )
        if not session or session["project_id"] != pid:
            raise ValueError("Session read belongs to another project")
        if session.get("status") == "dropped":
            raise ValueError(f"session_dropped: session {session_id} was dropped; start a new session")
        if requested and not same_path(requested, session["worktree"]):
            raise ValueError("Requested read worktree differs from session scope")
        return session["worktree"]
    if not requested:
        return None
    rows = db_find(ctx.store, "project_roots", {"project_id": pid}, columns=["path"])
    matched = match_registered_root(requested, [row["path"] for row in rows if isinstance(row.get("path"), str)])
    return matched if matched is not None else str(canonical_disk_path(requested))


def selected_memory_scope(pid: str, requested: str | None, scope: str | None) -> str | None:
    if scope and requested and not same_path(requested, scope):
        raise ValueError("resume_required: memory worktree does not match the session")
    return scope or (str(canonical_disk_path(requested)) if requested else None)


def person_imports(body: Any) -> None:
    """A memory import writes records that count as confirmed and can move on what a person confirmed
    here, so only a person runs it (#177): never a request that names a session. A dry run writes
    nothing and stays open to a session.
    """
    if body.session_id and not body.dry_run:
        from cairnmind.memory.confirmation import IMPORT_IN_SESSION

        raise ValueError(IMPORT_IN_SESSION)


def needs_shown_list(body: Any) -> None:
    """A published import that replaces a person's verdicts carries the list the person was shown (#304)."""
    if body.expected_replaced is None:
        raise ValueError(
            "Replacing what a person confirmed or disputed needs the list the person was shown "
            "(`expected_replaced`). Nothing was imported."
        )


def memory_write_authorization(
    ctx: ServiceContext,
    pid: str,
    requested: str | None,
    session_id: str | None,
    packet_id: str | None,
) -> tuple[str | None, _MemoryWriteAuthorizer | None]:
    """Keep file-lock -> DB-lock ordering, rechecking the actor in core's transaction.

    The worktree is hashed outside any transaction (#255): here for the first check, and again by
    ``require.refresh()``, which core calls right before it opens the transaction it calls ``require`` in.
    So the recheck compares the code as it was then, not as it was before core's own file work.
    """
    if not session_id:
        return requested, None
    from cairnmind.memory.integrations import drain_hook_spool

    drain_hook_spool(ctx.settings, ctx.store)
    code = ctx.sessions.code_scope(session_id, packet_id)
    require = _MemoryWriteAuthorizer(ctx, pid, requested, session_id, packet_id, code)
    # Reject an already-unacknowledged actor before creating filesystem output.
    # Core invokes require again while capturing/importing in its transaction.
    return require(), require


async def log_answer(
    ctx: ServiceContext,
    pid: str,
    body: AskBody,
    scope: str | None,
    answer_schema: dict[str, Any] | None,
    code: dict[str, Any],
    result: dict[str, Any],
) -> None:
    """Runs after the response is sent: a slow digest lookup or disk never delays an answer."""
    from cairnmind.agents import answer_log

    digest = None
    identity = getattr(ctx.model, "model_identity", None)
    if identity is not None:
        try:
            digest = await asyncio.wait_for(identity(ctx.settings.chat_model), 5)
        except Exception:  # noqa: BLE001 - the digest is optional in a log entry
            digest = None
    try:
        entry = answer_log.make_entry(
            ctx.settings,
            pid,
            body.question,
            result,
            worktree=scope,
            answer_schema=answer_schema,
            code=code,
            model_digest=digest,
        )
        if not await asyncio.to_thread(answer_log.append, ctx.settings, entry):
            log.warning("An answer was too large for the answer log and was not kept")
    except Exception as exc:  # noqa: BLE001 - the answer was sent; a log failure is only a warning
        log.warning("The answer log could not be written: %s", exc)


def _obs(ctx: ServiceContext) -> Any | None:
    obs = getattr(ctx, "observability", None)
    return obs if obs is not None and obs.enabled else None


def _record_ask_obs(ctx: ServiceContext, pid: str, result: dict[str, Any], duration_s: float) -> None:
    obs = _obs(ctx)
    if obs is None:
        return
    raw_diag = result.get("diagnostics")
    diag: dict[str, Any] = raw_diag if isinstance(raw_diag, dict) else {}
    status = str(result.get("status") or "unknown")
    code = str(diag.get("code") or status)
    mode = "deterministic" if code == "models_not_configured" else "llm"
    obs.inc("retrieval", "cairnmind_retrieval_queries_total", mode=mode, status=status)
    obs.observe("retrieval", "cairnmind_retrieval_duration_seconds", duration_s, mode=mode)
    held_raw = diag.get("held_back")
    held_count = sum(v for v in held_raw.values() if isinstance(v, int)) if isinstance(held_raw, dict) else 0
    obs.log(
        "ask",
        "ask_completed",
        project_id=pid,
        status=status,
        code=code,
        cached=bool(result.get("cached", False)),
        held_back=held_count,
        duration_ms=round(duration_s * 1000.0, 2),
    )
    if held_count > 0:
        obs.inc("security", "cairnmind_security_events_total", kind="ask_held_back", outcome="held")
        obs.audit_event("egress", "ask_context_filtered", "held", project_id=pid, held_back=held_count)
    calls = diag.get("model_calls")
    for call in calls if isinstance(calls, list) else ():
        if not isinstance(call, dict):
            continue
        role = str(call.get("phase") or "chat")
        outcome = "ok" if call.get("ok", True) else "error"
        obs.inc("llm", "cairnmind_llm_calls_total", role=role, outcome=outcome)
        elapsed_ms = call.get("elapsed_ms")
        if isinstance(elapsed_ms, (int, float)) and not isinstance(elapsed_ms, bool):
            obs.observe("llm", "cairnmind_llm_duration_seconds", float(elapsed_ms) / 1000.0, role=role)


def register_middleware_and_handlers(app: FastAPI, ctx: ServiceContext) -> None:
    from cairnmind.memory.memory import MemoryConflict
    from cairnmind.storage.arcade import ArcadeError

    @app.middleware("http")
    async def observability_http_middleware(request: Request, call_next: Callable[[Request], Any]) -> Any:
        obs = _obs(ctx)
        if obs is None:
            return await call_next(request)
        started = time.monotonic()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = getattr(response, "status_code", 200)
            return response
        finally:
            duration_s = max(0.0, time.monotonic() - started)
            route = request.scope.get("route")
            route_path = getattr(route, "path", None)
            if not isinstance(route_path, str) or not route_path:
                route_path = request.url.path if status_code < 404 else "unmatched"
            method = request.method.upper()
            status_class = f"{int(status_code) // 100}xx"
            obs.inc("http", "cairnmind_http_requests_total", method=method, route=route_path, status_class=status_class)
            obs.observe("http", "cairnmind_http_request_duration_seconds", duration_s, method=method, route=route_path)
            obs.log(
                "http",
                "http_request",
                method=method,
                route=route_path,
                status=int(status_code),
                duration_ms=round(duration_s * 1000.0, 2),
            )

    @app.middleware("http")
    async def migration_quiesce_middleware(request: Request, call_next: Callable[[Request], Any]) -> Any:
        from cairnmind.storage.migration import is_migration_in_progress

        if request.url.path not in {"/health", "/shutdown", "/internal/reload-store"} and is_migration_in_progress(
            ctx.settings.data_dir
        ):
            return JSONResponse(
                status_code=503,
                content={
                    "detail": "Storage migration is currently in progress; retry after cutover.",
                    "error_code": "migration_in_progress",
                },
            )
        return await call_next(request)

    @app.exception_handler(ValueError)
    async def bad_input(request: Request, exc: ValueError) -> JSONResponse:
        from cairnmind.memory.confirmation import ConfirmationRefused
        from cairnmind.store import RecordRefused

        status = (
            409
            if (
                isinstance(exc, MemoryConflict)
                or any(word in str(exc).lower() for word in ("version", "conflict", "stale", "resume_required"))
            )
            else 400
        )
        if isinstance(exc, ConfirmationRefused):
            # Not something to read again and retry (#177), whatever words the refusal uses ("conflict inbox").
            # Marked, so that the built-in agent hands the model this reason and what to do instead (#240).
            return JSONResponse(status_code=400, content={"detail": str(exc), "refusal": "confirmation"})
        if isinstance(exc, RecordRefused):
            # The store's fixed sentence about the record's shape, marked like record_error's (#240).
            return JSONResponse(status_code=400, content={"detail": str(exc), "refusal": "record"})
        return JSONResponse(status_code=status, content={"detail": str(exc)})

    @app.exception_handler(ArcadeError)
    async def backend_unavailable(request: Request, exc: ArcadeError) -> JSONResponse:
        return JSONResponse(status_code=503, content={"detail": str(exc), "backend": "arcadedb"})

    configured_host = (ctx.settings.host or "").strip().strip("[]").lower()

    @app.middleware("http")
    async def loopback_origin_and_host_guard(request: Request, call_next: Callable[[Request], Any]) -> Any:
        if not _is_allowed_service_host(request, configured_host):
            return JSONResponse(status_code=403, content={"detail": "Forbidden Host header"})
        if not _is_allowed_service_origin(request, configured_host):
            return JSONResponse(status_code=403, content={"detail": "Forbidden cross-origin request"})
        return await call_next(request)


def register_admin_routes(app: FastAPI, ctx: ServiceContext, auth: list[Any]) -> None:
    @app.get("/health")
    async def health() -> JSONResponse:
        # The command that started this service, if one did, in a header: the body is a frozen contract (#602).
        return JSONResponse({
            "service": SERVICE_NAMES[0],
            "version": __version__,
            "instance": instance_id(ctx.settings),
            "backend": ctx.active_backend_label(),
        }, headers={"X-Cairnmind-Started-By": os.environ.get("CAIRNMIND_STARTED_BY", "")})

    @app.get("/metrics", dependencies=auth)
    async def metrics() -> Any:
        obs = _obs(ctx)
        if obs is None or not obs.config.metrics.enabled or not obs.config.metrics.prometheus:
            return JSONResponse(status_code=404, content={"detail": "Metrics are disabled in observability configuration."})
        return PlainTextResponse(
            obs.metrics.render_prometheus(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.post("/internal/reload-store", dependencies=auth)
    async def reload_store() -> dict[str, Any]:
        from cairnmind.storage.store_writer import StoreNotWriter
        from cairnmind.store import Store

        reloaded_settings = Settings.load(ctx.settings.data_dir, create=False)
        new_store = await asyncio.to_thread(Store, reloaded_settings.data_dir, settings=reloaded_settings)
        new_store.relative_paths = False
        if new_store.not_writer:
            new_store.close()
            raise StoreNotWriter(new_store.not_writer)
        old_store = ctx.store
        ctx.settings = reloaded_settings
        ctx.store = new_store
        ctx.retriever.reload(new_store, reloaded_settings)
        agent_retriever = getattr(ctx.agent, "retriever", None)
        if agent_retriever is not None and agent_retriever is not ctx.retriever and hasattr(agent_retriever, "reload"):
            agent_retriever.reload(new_store, reloaded_settings)
        ctx.agent.store = new_store
        ctx.agent.settings = reloaded_settings
        ctx.plans.store = new_store
        ctx.sessions.store = new_store
        ctx.sessions.settings = reloaded_settings
        ctx.memory.store = new_store
        app.state.store = new_store
        inspector_rebind = getattr(app.state, "inspector_rebind", None)
        if callable(inspector_rebind):
            inspector_rebind(new_store, reloaded_settings)
        ui_adapter = getattr(app.state, "ui_live_adapter", None)
        if ui_adapter is not None:
            ui_adapter.store = new_store
            ui_adapter.settings = reloaded_settings
        ctx.cache.clear()
        try:
            await asyncio.to_thread(old_store.close)
        except Exception as exc:
            log.debug("Failed to close previous store after reload: %s", exc)
        return {"reloaded": True, "backend": ctx.active_backend_label()}

    @app.get("/status", dependencies=auth)
    async def status(project: str | None = None, session_id: str | None = None) -> dict[str, Any]:
        from cairnmind.agents import knowledge_mode
        from cairnmind.cli_cmds.topology import topology
        from cairnmind.memory.project_folders import unavailable
        from cairnmind.storage.database_mode import storage_summary

        if session_id is not None:
            if not session_id.strip():
                raise ValueError("Session status read requires a valid session_id")
            if not project or not project.strip():
                raise ValueError("Session status read requires a project")
            pid = (await asyncio.to_thread(resolve_project, ctx, project))["id"]
            await asyncio.to_thread(read_scope, ctx, pid, None, session_id)
        else:
            pid = (await asyncio.to_thread(resolve_project, ctx, project))["id"] if project else None
        result = await asyncio.to_thread(ctx.store.status, pid)
        error_rows = await asyncio.to_thread(ctx.store.recent_job_errors, pid)
        pipeline = await asyncio.to_thread(ctx.store.job_summary, pid)
        writer = await asyncio.to_thread(ctx.store.writer_state)
        inf = ctx.inference_status()
        if session_id is not None:
            result = {**result, "unassigned_sources": 0, "inbox": 0}
            scoped_ids = [pid] if pid in inf.get("project_ids", []) else []
            scoped_inf = {
                **inf,
                "project_ids": scoped_ids,
                "mode": (
                    "deferred"
                    if inf.get("mode") == "selected_projects" and not scoped_ids
                    else inf.get("mode")
                ),
            }
            bg = {
                **ctx.background_status,
                "scanner_error": None,
                "scip_error": None,
                "memory_error": None,
                "inference": scoped_inf,
            }
            for key in ("scan_errors", "embedding_missing", "embedding_held_back"):
                bg.pop(key, None)
            inference_queue = 0
            cached_answers = 0
        else:
            bg = {**ctx.background_status, "inference": inf}
            inference_queue = ctx.inference.queue.qsize()
            cached_answers = len(ctx.cache)
        # The service's own settings, loaded when it started; its model servers are not asked here, so the
        # evaluation reads "not checked" (cairnmind doctor checks it).
        report = {
            **result,
            "writer": writer,
            "storage": storage_summary(ctx.settings),
            "topology": topology(ctx.settings, writer=writer),
            "background": bg,
            "pipeline_jobs": pipeline,
            "inference_queue": inference_queue,
            "cached_answers": cached_answers,
            "recent_job_errors": error_rows,
            "unavailable_folders": await asyncio.to_thread(unavailable, ctx.store, pid),
        }
        if not pid:  # what is left of a deleted project's memory (#347)
            from cairnmind.memory.project_forget import history

            report["deleted_projects"] = await asyncio.to_thread(history, ctx.store)
        if not ctx.models_on:
            report.update(knowledge_mode.status_fields(pipeline, ctx.settings))
        return report

    @app.post("/background-inference/enable", dependencies=auth)
    async def enable_background_inference(body: BackgroundInferenceBody) -> dict[str, Any]:
        from cairnmind.agents import knowledge_mode
        from cairnmind.cli_cmds.first_start import PROCESS_OFF, PROCESS_RESTART

        selected = await asyncio.to_thread(resolve_project, ctx, body.project)
        pid = selected["id"]

        def authorize_enable(scope: str | None) -> None:
            requested = selected_memory_scope(pid, body.worktree, scope) or selected["root"]
            rows = db_find(ctx.store, "project_roots", {"project_id": pid}, columns=["path"])
            if match_registered_root(requested, [row["path"] for row in rows]) is None:
                raise ValueError("Background processing requires a registered project worktree")

        await asyncio.to_thread(write_scoped, ctx, pid, body.session_id, body.packet_id, authorize_enable)
        notice = (
            {}
            if ctx.models_on
            else {"notice": PROCESS_RESTART if knowledge_mode.restart_pending(ctx.settings) else PROCESS_OFF}
        )
        return {**ctx.enable_background(pid), **notice}  # the panel shows it

    @app.get("/jobs", dependencies=auth)
    async def jobs_list(
        project: str,
        state: str | None = None,
        kind: str | None = None,
        limit: int = 50,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        pid = resolve_project(ctx, project)["id"]
        await asyncio.to_thread(read_scope, ctx, pid, None, session_id)
        rows = await asyncio.to_thread(ctx.store.list_jobs, pid, state, kind, limit)
        return {"jobs": rows, "summary": await asyncio.to_thread(ctx.store.job_summary, pid), "limit": limit}

    @app.get("/jobs/{job_id}", dependencies=auth)
    async def job_show(job_id: str, project: str, session_id: str | None = None) -> dict[str, Any]:
        from cairnmind.store import JobNotFoundError

        pid = resolve_project(ctx, project)["id"]
        await asyncio.to_thread(read_scope, ctx, pid, None, session_id)
        try:
            return await asyncio.to_thread(ctx.store.job_status, pid, job_id)
        except JobNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @app.post("/jobs/{job_id}/retry", dependencies=auth)
    async def job_retry(job_id: str, body: JobRetryBody) -> dict[str, Any]:
        from cairnmind.store import JobNotFoundError

        try:
            pid = resolve_project(ctx, body.project)["id"]
        except ValueError:
            raise HTTPException(status_code=404, detail="Unknown project") from None
        try:
            result = await asyncio.to_thread(
                write_scoped,
                ctx,
                pid,
                body.session_id,
                body.packet_id,
                lambda scope: ctx.store.retry_job(
                    pid, job_id, body.expected_attempts, include_omissions=body.include_omissions
                ),
            )
        except JobNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        response = {"job": result, "retried": True}
        if result.get("kind") in {"embed", "extract"}:
            response["background_inference"] = ctx.enable_background(pid)
        return response

    @app.post("/shutdown", dependencies=auth)
    async def shutdown() -> dict[str, Any]:
        callback = getattr(app.state, "shutdown", None)
        if callback:
            callback()
        return {"stopping": bool(callback)}


def _resolve_project_root(raw_root: str) -> Path:
    try:
        root = Path(raw_root).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("Project root is unavailable") from exc
    if not root.is_dir():
        raise ValueError("Project root must be an existing directory")
    return canonical_disk_path(root)


def _resolve_worktree_path(raw_worktree: str) -> str:
    return str(canonical_disk_path(raw_worktree))


def register_project_routes(app: FastAPI, ctx: ServiceContext, auth: list[Any]) -> None:
    @app.get("/projects", dependencies=auth)
    async def projects() -> list[dict[str, Any]]:
        return await asyncio.to_thread(ctx.store.list_projects)

    @app.post("/projects", dependencies=auth)
    async def register_project(body: RegisterProjectBody) -> dict[str, Any]:
        root = await asyncio.to_thread(_resolve_project_root, body.root)
        from cairnmind.memory.project_removal import add_outcome, removed_rows

        known = {row["id"] for row in await asyncio.to_thread(ctx.store.list_projects)}
        removed = await asyncio.to_thread(removed_rows, ctx.store)
        created = await asyncio.to_thread(ctx.store.add_project, body.name, root, not body.fresh)
        ctx.cache.clear()
        if body.no_scip:
            scip_info = {"mode": "skipped", "detected_languages": [], "queued": False, "job_id": None}
        else:
            from cairnmind.scip.scip_ingest import enqueue_project_scip

            scip_info = await asyncio.to_thread(enqueue_project_scip, ctx.store, ctx.settings, created["id"], root)
        scip_extra = {"scip": scip_info} if (scip_info.get("queued") or scip_info.get("detected_languages")) else {}
        # Said, never silent (#327): a removed project that came back is not a new one, and one that keeps its
        # memory under this name or folder was not brought back.
        return {"project": created, **scip_extra, **add_outcome(removed, known, created)[2]}

    @app.get("/project-roots", dependencies=auth)
    async def project_roots(project: str) -> dict[str, Any]:
        found = cast(dict[str, Any], resolve_project(ctx, project))
        rows = await asyncio.to_thread(
            db_find,
            ctx.store,
            "project_roots",
            {"project_id": found["id"]},
            columns=["id", "path", "machine", "host"],
            order_by=[asc("path")],
        )
        from cairnmind.memory.project_folders import entry, folder_states

        # From the rows read above, so the answer costs no second query on a workspace that polls it.
        away = await asyncio.to_thread(
            lambda: [
                entry(found, folder)
                for folder in folder_states(ctx.store, found, rows)
                if folder["state"] != "available"
            ]
        )
        return {"roots": [row["path"] for row in rows], "unavailable": sorted(away, key=lambda i: i["root"])}

    @app.post("/ingest", dependencies=auth)
    async def ingest(body: ProjectBody) -> dict[str, Any]:
        from cairnmind.scip.ingest import index_project

        result = await asyncio.to_thread(index_project, ctx.store, resolve_project(ctx, body.project)["id"])
        ctx.cache.clear()
        return result

    @app.post("/import", dependencies=auth)
    async def import_sources(body: ImportBody) -> dict[str, Any]:
        from cairnmind.scip.ingest import import_history

        if not Path(body.path).is_absolute():
            raise ValueError("The import path must be given as a full path.")
        pid = resolve_project(ctx, body.project)["id"] if body.project else None
        result = await asyncio.to_thread(import_history, ctx.store, Path(body.path), pid, body.client)
        ctx.cache.clear()
        return result


def register_memory_routes(app: FastAPI, ctx: ServiceContext, auth: list[Any]) -> None:
    @app.post("/memory/preview", dependencies=auth)
    async def memory_preview(body: MemoryPreviewBody) -> dict[str, Any]:
        pid = resolve_project(ctx, body.project)["id"]
        scope = await asyncio.to_thread(read_scope, ctx, pid, body.worktree, body.session_id)
        return await asyncio.to_thread(
            ctx.memory.preview,
            pid,
            scope,
            profile=body.profile,
            include_transcripts=body.include_transcripts,
            skip_uncommitted=body.skip_uncommitted,
            redact=body.redact,
        )

    @app.post("/memory/snapshot", dependencies=auth)
    async def memory_snapshot(body: MemorySnapshotExportBody) -> dict[str, Any]:
        pid = resolve_project(ctx, body.project)["id"]
        scope, authorize = await asyncio.to_thread(
            memory_write_authorization, ctx, pid, body.worktree, body.session_id, body.packet_id
        )
        return await asyncio.to_thread(
            ctx.memory.snapshot,
            pid,
            scope,
            authorize=authorize,
            profile=body.profile,
            include_transcripts=body.include_transcripts,
            skip_uncommitted=body.skip_uncommitted,
            redact=body.redact,
        )

    @app.post("/memory/inspect", dependencies=auth)
    async def memory_inspect(body: MemoryInspectBody) -> dict[str, Any]:
        from cairnmind.memory.memory import inspect_snapshot

        if not Path(body.path).is_absolute():
            raise ValueError("The memory snapshot path must be given as a full path.")
        result = await asyncio.to_thread(inspect_snapshot, body.path)
        if body.session_id:
            await asyncio.to_thread(read_scope, ctx, result["project"]["id"], None, body.session_id)
        return result

    @app.post("/memory/import", dependencies=auth)
    async def memory_import(body: MemoryImportBody, request: Request) -> dict[str, Any]:
        from cairnmind.memory.memory import inspect_snapshot

        if body.replace_confirmed and not body.dry_run and not body.session_id:
            # A request that names a session is refused below with its own sentence; it never carries the proof.
            await person_proof.require(request, ctx.settings, person_proof.IMPORT_REPLACE)
            needs_shown_list(body)
        if not Path(body.path).is_absolute():
            raise ValueError("The memory snapshot path must be given as a full path. Nothing was imported.")
        if not Path(body.root).is_absolute():
            raise ValueError("The destination folder must be given as a full path. Nothing was imported.")
        # Bind authorization to the exact fully validated package. The importer
        # rechecks this identity, so swapping a manifest cannot change scope.
        inspected = await asyncio.to_thread(inspect_snapshot, body.path)
        pid = inspected["project"]["id"]

        def restore(scope: str | None, authorize: _MemoryWriteAuthorizer | None = None) -> dict[str, Any]:
            selected_memory_scope(pid, body.root, scope)
            person_imports(body)  # After the scope checks: a session learns of another project's memory as before.
            return ctx.memory.import_snapshot(
                body.path,
                body.root,
                body.name,
                body.dry_run,
                expected_snapshot_id=inspected["snapshot_id"],
                expected_project_id=pid,
                authorize=authorize,
                replace_confirmed=body.replace_confirmed,
                expected_replaced=body.expected_replaced,
                heal_quotes=body.heal_quotes,
            )

        if body.dry_run:
            scope = await asyncio.to_thread(read_scope, ctx, pid, body.root, body.session_id)
            return await asyncio.to_thread(restore, scope)
        scope, authorize = await asyncio.to_thread(
            memory_write_authorization, ctx, pid, body.root, body.session_id, body.packet_id
        )
        result = await asyncio.to_thread(restore, scope, authorize)
        ctx.cache.clear()
        from cairnmind.scip.ingest import forget_index_signature

        forget_index_signature(ctx.store, pid)
        return result

    @app.post("/memory/publish", dependencies=auth)
    async def memory_publish(body: MemoryPublishBody) -> dict[str, Any]:
        # Team memory (#170): one file per confirmed record, written into the worktree; never committed.
        from cairnmind.memory.memory_published import Publisher

        pid = resolve_project(ctx, body.project)["id"]
        if body.preview:
            scope = await asyncio.to_thread(read_scope, ctx, pid, body.worktree, body.session_id)
            return await asyncio.to_thread(
                Publisher(ctx.store).publish, pid, scope, preview=True, new_package=body.new_package
            )
        scope, authorize = await asyncio.to_thread(
            memory_write_authorization, ctx, pid, body.worktree, body.session_id, body.packet_id
        )
        return await asyncio.to_thread(
            Publisher(ctx.store).publish, pid, scope, authorize=authorize, new_package=body.new_package
        )

    @app.post("/memory/carrier", dependencies=auth)
    async def memory_carrier(body: MemoryCarrierBody) -> dict[str, Any]:
        # Where published memory goes (#173): a person's choice, never a coding session's; nothing is moved.
        from cairnmind.memory.memory_published_carrier import configure

        pid = resolve_project(ctx, body.project)["id"]
        if body.session_id:
            raise ValueError("Where published memory goes is chosen only by a person, not inside a coding session")
        worktree = await asyncio.to_thread(_resolve_worktree_path, body.worktree) if body.worktree else None
        return await asyncio.to_thread(configure, ctx.store, pid, body.kind, body.path, worktree)

    @app.post("/memory/import-published", dependencies=auth)
    async def memory_import_published(body: MemoryImportPublishedBody, request: Request) -> dict[str, Any]:
        if body.replace_confirmed and not body.dry_run and not body.session_id:
            # A request that names a session is refused below with its own sentence; it never carries the proof.
            await person_proof.require(request, ctx.settings, person_proof.IMPORT_REPLACE)
            needs_shown_list(body)
        from cairnmind.memory.memory_published_import import PublishedImporter

        if not Path(body.path).is_absolute():
            # Never read against the service's own working directory (#304).
            raise ValueError("The published memory folder must be given as a full path. Nothing was imported.")
        pid = resolve_project(ctx, body.project)["id"]
        authorize = None
        if (body.take_published or body.replace_confirmed) and body.session_id:
            # Putting the published side over a record that diverged here, or over one confirmed or disputed
            # here, replaces a person's own verdict (#177): that choice is a person's, never a coding
            # session's, and a session cannot preview it as if it were one.
            raise ValueError(
                "Taking the published side of a record that diverged here, or that was confirmed or "
                "disputed here, is chosen only by a person, not inside a coding session"
            )
        person_imports(body)
        if body.dry_run:
            await asyncio.to_thread(read_scope, ctx, pid, None, body.session_id)
        else:
            _, authorize = await asyncio.to_thread(
                memory_write_authorization, ctx, pid, None, body.session_id, body.packet_id
            )
        result = await asyncio.to_thread(
            PublishedImporter(ctx.store).import_published,
            body.path,
            pid,
            dry_run=body.dry_run,
            bind=body.bind,
            take_published=body.take_published,
            authorize=authorize,
            replace_confirmed=body.replace_confirmed,
            expected_replaced=body.expected_replaced,
        )
        if not body.dry_run:
            ctx.cache.clear()
        return result

    @app.post("/memory/import-commit", dependencies=auth)
    async def memory_import_commit(body: MemoryImportCommitBody, request: Request) -> dict[str, Any]:
        if body.replace_confirmed and not body.dry_run and not body.session_id:
            # A request that names a session is refused below with its own sentence; it never carries the proof.
            await person_proof.require(request, ctx.settings, person_proof.IMPORT_REPLACE)
            needs_shown_list(body)
        # The main-branch import (#172): a commit's published memory, re-checked against that commit's code.
        from cairnmind.memory.memory_published_main import import_commit

        pid = resolve_project(ctx, body.project)["id"]
        authorize = None
        person_imports(body)
        if body.dry_run:
            scope = await asyncio.to_thread(read_scope, ctx, pid, body.worktree, body.session_id)
        else:
            scope, authorize = await asyncio.to_thread(
                memory_write_authorization, ctx, pid, body.worktree, body.session_id, body.packet_id
            )
        result = await asyncio.to_thread(
            import_commit,
            ctx.store,
            pid,
            body.revision,
            worktree=scope,
            dry_run=body.dry_run,
            bind=body.bind,
            authorize=authorize,
            replace_confirmed=body.replace_confirmed,
            expected_replaced=body.expected_replaced,
        )
        if not body.dry_run:
            ctx.cache.clear()
        return result

    @app.post("/memory/heal", dependencies=auth)
    async def memory_heal(body: MemoryHealBody) -> dict[str, Any]:
        from cairnmind.memory.quote_healing import heal_project_quotes

        pid = resolve_project(ctx, body.project)["id"]
        if body.dry_run:
            scope = await asyncio.to_thread(read_scope, ctx, pid, body.worktree, body.session_id)
            return await asyncio.to_thread(
                heal_project_quotes,
                ctx.store,
                pid,
                scope,
                target_commit=body.target_commit,
                dry_run=True,
                expected_versions=body.expected_versions,
                expected_snapshot_id=body.expected_snapshot_id,
                record_ids=body.record_ids,
                actor=body.session_id or "service_api",
            )
        scope, authorize = await asyncio.to_thread(
            memory_write_authorization, ctx, pid, body.worktree, body.session_id, body.packet_id
        )
        result = await asyncio.to_thread(
            heal_project_quotes,
            ctx.store,
            pid,
            scope,
            target_commit=body.target_commit,
            dry_run=False,
            expected_versions=body.expected_versions,
            expected_snapshot_id=body.expected_snapshot_id,
            record_ids=body.record_ids,
            actor=body.session_id or "service_api",
            authorize=authorize,
            session_id=body.session_id,
        )
        ctx.cache.clear()
        return result

    @app.get("/memory/heal-audit", dependencies=auth)
    async def memory_heal_audit(
        project: str,
        record_id: str | None = None,
        limit: int = 100,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        from cairnmind.memory.quote_healing import healing_audit_log

        pid = resolve_project(ctx, project)["id"]
        await asyncio.to_thread(read_scope, ctx, pid, None, session_id)
        items = await asyncio.to_thread(healing_audit_log, ctx.store, pid, record_id=record_id, limit=limit)
        return {"project_id": pid, "items": items, "total": len(items)}

    @app.get("/memory/status", dependencies=auth)
    async def memory_status(
        project: str,
        worktree: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        pid = resolve_project(ctx, project)["id"]
        scope = await asyncio.to_thread(read_scope, ctx, pid, worktree, session_id)
        result = await asyncio.to_thread(ctx.memory.status, pid, scope)
        from cairnmind.memory.memory_published import publication_status

        result["published"] = await asyncio.to_thread(publication_status, ctx.store, pid, scope)
        return result

    @app.patch("/memory/settings", dependencies=auth)
    async def memory_settings(body: MemorySettingsBody) -> dict[str, Any]:
        pid = resolve_project(ctx, body.project)["id"]
        return await asyncio.to_thread(
            write_scoped,
            ctx,
            pid,
            body.session_id,
            body.packet_id,
            lambda scope: ctx.memory.configure_auto(
                pid,
                body.enabled,
                body.interval_minutes,
                selected_memory_scope(pid, body.worktree, scope),
            ),
        )


def register_plan_routes(app: FastAPI, ctx: ServiceContext, auth: list[Any]) -> None:
    @app.get("/plans", dependencies=auth)
    async def list_plans(project: str) -> dict[str, Any]:
        return {"plans": await asyncio.to_thread(ctx.plans.list, resolve_project(ctx, project)["id"])}

    @app.get("/plans/{plan_id}", dependencies=auth)
    async def get_plan(plan_id: str, project: str) -> dict[str, Any]:
        return await asyncio.to_thread(ctx.plans.get, resolve_project(ctx, project)["id"], plan_id)

    @app.post("/plans/save", dependencies=auth)
    async def save_plan(body: PlanSaveBody) -> dict[str, Any]:
        pid = resolve_project(ctx, body.project)["id"]

        def save(scope: str | None) -> dict[str, Any]:
            if scope and body.worktree and not same_path(body.worktree, scope):
                raise ValueError("resume_required: worktree does not match the session")
            target = scope or (str(canonical_disk_path(body.worktree)) if body.worktree else None)
            return ctx.plans.save(
                pid,
                body.plan,
                body.steps,
                body.idempotency_key,
                body.expected_version,
                body.task_versions,
                target,
                body.activate,
            )

        from cairnmind.memory.verification import completion_preflight_for_plan

        def _preflight_plan(pre_scope: str | None) -> AbstractContextManager[Any]:
            if pre_scope and body.worktree and not same_path(body.worktree, pre_scope):
                return nullcontext()
            plan_id = body.plan.get("id") if isinstance(body.plan, dict) else None
            return completion_preflight_for_plan(
                ctx.store, pid, body.steps, pre_scope or body.worktree, plan_id=plan_id
            )

        result = await asyncio.to_thread(
            write_scoped,
            ctx,
            pid,
            body.session_id,
            body.packet_id,
            save,
            before_tx=_preflight_plan,
        )
        ctx.cache.clear()
        return result

    @app.post("/plans/next", dependencies=auth)
    async def next_task(
        body: PlanNextBody,
        external_project: str | None = Header(default=None, alias="X-Cairnmind-External-Project"),
    ) -> dict[str, Any]:
        pid = resolve_project(ctx, body.project)["id"]
        enforce_external_project_scope(ctx, pid, external_project)
        scope = await asyncio.to_thread(read_scope, ctx, pid, body.worktree, body.session_id)

        def read() -> dict[str, Any]:
            result = ctx.plans.next_task(pid, body.plan_id, scope)
            session_held: tuple[str, ...] = ()
            if body.session_id:
                session_held = tuple(ctx.sessions._session(body.session_id).get("held_classes") or ())
            held_set = frozenset(session_held)
            if "project" not in held_set and result.get("task") and result["task"].get("metadata", {}).get("scope"):
                from cairnmind.memory.scope import drift_warning, scope_drift

                warning = drift_warning(scope_drift(ctx.store, result["task"], scope))
                if warning:
                    result["warnings"] = [warning]
            if held_set:
                from cairnmind.memory.memory_egress import (
                    HOSTED_RECORDS_HELD,
                    Gate,
                    filter_workflow_for_gate,
                    ordered,
                )
                from cairnmind.memory.sensitivity import (
                    earlier_source_ids,
                    record_sensitivity,
                    source_rows,
                )
                from cairnmind.storage.storage_query import db_find, is_in

                gate = Gate(ctx.store, held_set)
                orig_plan = result.get("plan")
                orig_task = result.get("task")
                orig_blocked = list(result.get("blocked") or [])
                plan_row = orig_plan if isinstance(orig_plan, dict) else None
                task_row = orig_task if isinstance(orig_task, dict) else None
                known_rows: dict[str, dict[str, Any]] = {}
                for row in (plan_row, task_row):
                    if row is not None and isinstance(row.get("id"), str):
                        known_rows[row["id"]] = row
                blocked_ids = [
                    ident
                    for item in orig_blocked
                    for ident in (item.get("task_id"), *(item.get("dependency_ids") or []))
                    if isinstance(ident, str) and ident not in known_rows
                ]
                if blocked_ids:
                    for row in db_find(
                        ctx.store,
                        "records",
                        is_in("id", list(dict.fromkeys(blocked_ids))),
                    ):
                        known_rows[row["id"]] = row

                shown_plan, shown_task, workflow_reason, kept_blocked = filter_workflow_for_gate(
                    ctx.store,
                    gate,
                    plan=plan_row,
                    task=task_row,
                    reason=str(result.get("reason") or "no_active_plan"),
                    blocked=orig_blocked,
                    known_rows=known_rows,
                )

                annotate_rows: list[dict[str, Any]] = []
                if isinstance(shown_plan, dict):
                    annotate_rows.append(shown_plan)
                if isinstance(shown_task, dict):
                    annotate_rows.append(shown_task)
                for item in kept_blocked:
                    btid = item.get("task_id")
                    if isinstance(btid, str) and btid in known_rows:
                        annotate_rows.append(known_rows[btid])
                    for did in item.get("dependency_ids") or []:
                        if isinstance(did, str) and did in known_rows:
                            annotate_rows.append(known_rows[did])

                sens_by_id: dict[str, str] = {}
                if annotate_rows:
                    annotate_ids = list(
                        dict.fromkeys(r["id"] for r in annotate_rows if isinstance(r.get("id"), str))
                    )
                    earlier = earlier_source_ids(ctx.store, annotate_ids)
                    all_sids = [
                        sid
                        for r in annotate_rows
                        for sid in [*(r.get("source_ids") or []), *earlier.get(r.get("id", ""), ())]
                    ]
                    sources = source_rows(ctx.store, all_sids)
                    for r in annotate_rows:
                        rid = r.get("id")
                        if isinstance(rid, str) and rid not in sens_by_id:
                            sens_by_id[rid] = record_sensitivity(r, sources, earlier.get(rid, ()))

                if isinstance(shown_plan, dict):
                    pid_val = shown_plan.get("id")
                    if isinstance(pid_val, str) and pid_val in sens_by_id:
                        shown_plan = {**shown_plan, "sensitivity": sens_by_id[pid_val]}
                if isinstance(shown_task, dict):
                    tid_val = shown_task.get("id")
                    if isinstance(tid_val, str) and tid_val in sens_by_id:
                        shown_task = {**shown_task, "sensitivity": sens_by_id[tid_val]}
                enriched_blocked: list[dict[str, Any]] = []
                for item in kept_blocked:
                    entry = dict(item)
                    btid = entry.get("task_id")
                    if isinstance(btid, str) and btid in sens_by_id:
                        entry["sensitivity"] = sens_by_id[btid]
                    dep_sens = {
                        did: sens_by_id[did]
                        for did in entry.get("dependency_ids") or []
                        if isinstance(did, str) and did in sens_by_id
                    }
                    if dep_sens:
                        entry["dependency_sensitivities"] = dep_sens
                    enriched_blocked.append(entry)

                result["plan"] = shown_plan
                result["task"] = shown_task
                result["reason"] = workflow_reason
                result["blocked"] = enriched_blocked
                if (
                    (plan_row is not None and shown_plan is None)
                    or (task_row is not None and shown_task is None)
                    or gate.records
                    or "project" in held_set
                ):
                    result.pop("warnings", None)
                if gate.records:
                    hb = gate.summary()
                    result["held_back"] = {
                        "classes": hb["classes"] if hb is not None else ordered(held_set),
                        "records": len(gate.records),
                        "message": HOSTED_RECORDS_HELD,
                    }
            return result

        return await asyncio.to_thread(read)

    @app.post("/plans/activate", dependencies=auth)
    async def activate_plan(body: PlanActivateBody) -> dict[str, Any]:
        pid = resolve_project(ctx, body.project)["id"]

        def activate(scope: str | None) -> dict[str, Any]:
            if scope and body.worktree and not same_path(body.worktree, scope):
                raise ValueError("resume_required: worktree does not match the session")
            return ctx.plans.activate(
                pid,
                body.plan_id,
                scope or (str(canonical_disk_path(body.worktree)) if body.worktree else None),
            )

        result = await asyncio.to_thread(write_scoped, ctx, pid, body.session_id, body.packet_id, activate)
        ctx.cache.clear()
        return result


def register_session_routes(app: FastAPI, ctx: ServiceContext, auth: list[Any]) -> None:
    @app.post("/sessions/prepare", dependencies=auth)
    async def prepare_session(body: SessionPrepareBody) -> dict[str, Any]:
        from cairnmind.memory.integrations import drain_hook_spool

        await asyncio.to_thread(drain_hook_spool, ctx.settings, ctx.store)
        return await asyncio.to_thread(
            ctx.sessions.prepare,
            resolve_project(ctx, body.project)["id"],
            body.client,
            body.worktree,
            body.session_id,
            body.reason,
            held_classes=body.held_classes,
        )

    @app.post("/sessions/context", dependencies=auth)
    async def resume_context(body: SessionContextBody) -> dict[str, Any]:
        from cairnmind.memory.integrations import drain_hook_spool

        await asyncio.to_thread(drain_hook_spool, ctx.settings, ctx.store)
        if (
            body.packet_id is not None
            and body.expected_packet_id is not None
            and body.packet_id != body.expected_packet_id
        ):
            raise ValueError("resume_required: conflicting requested packet identities")
        expected = body.packet_id if body.packet_id is not None else body.expected_packet_id
        if expected is not None:
            if body.short:
                raise ValueError(
                    "short is only for a read of the current packet; an exact packet read "
                    "always returns the whole packet"
                )
            return await asyncio.to_thread(ctx.sessions.exact_context, body.session_id, expected)
        return await asyncio.to_thread(ctx.sessions.resume_context, body.session_id, body.short)

    @app.post("/sessions/ack", dependencies=auth)
    async def acknowledge_resume(body: SessionAckBody) -> dict[str, Any]:
        from cairnmind.memory.integrations import drain_hook_spool

        await asyncio.to_thread(drain_hook_spool, ctx.settings, ctx.store)
        return await asyncio.to_thread(
            ctx.sessions.ack, body.session_id, body.packet_id, body.packet_hash, body.readback
        )

    @app.post("/sessions/agent/archive", dependencies=auth)
    async def archive_agent_session(body: AgentArchiveBody) -> dict[str, Any]:
        # The body selects only a bound logical session. Paths, events and
        # claims of successful archiving are never supplied by the caller.
        result = await asyncio.to_thread(ctx.sessions.archive_agent_journal, body.session_id)
        ctx.cache.clear()
        return result

    @app.get("/sessions/{session_id}", dependencies=auth)
    async def session_status(session_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(ctx.sessions.status, session_id)


def _session_held_classes(ctx: ServiceContext, session_id: str | None) -> frozenset[str]:
    if not session_id:
        return frozenset()
    session = ctx.sessions._session(session_id)
    held = session.get("held_classes")
    return frozenset(held) if held else frozenset()


def register_core_routes(app: FastAPI, ctx: ServiceContext, auth: list[Any]) -> None:
    @app.get("/context", dependencies=auth)
    async def context(
        project: str,
        worktree: str | None = None,
        session_id: str | None = None,
        external_project: str | None = Header(default=None, alias="X-Cairnmind-External-Project"),
    ) -> dict[str, Any]:
        pid = resolve_project(ctx, project)["id"]
        enforce_external_project_scope(ctx, pid, external_project)
        scope = await asyncio.to_thread(read_scope, ctx, pid, worktree, session_id)
        held = await asyncio.to_thread(_session_held_classes, ctx, session_id)
        if not held:
            return await asyncio.to_thread(ctx.retriever.context, pid, scope)

        def read_gated() -> dict[str, Any]:
            from cairnmind.memory.memory_egress import ASK, Gate

            gate = Gate(ctx.store, held)
            token = ASK.set(gate)
            try:
                result = ctx.retriever.context(pid, scope)
            finally:
                ASK.reset(token)
            summary = gate.summary()
            return {**result, "held_back": summary} if summary is not None else result

        return await asyncio.to_thread(read_gated)

    @app.get("/brief", dependencies=auth)
    async def brief(
        project: str,
        worktree: str | None = None,
        session_id: str | None = None,
        external_project: str | None = Header(default=None, alias="X-Cairnmind-External-Project"),
    ) -> dict[str, Any]:
        # Built from stored rows and Git only; this route never reaches the model queue.
        from cairnmind.memory.brief import build_brief

        pid = resolve_project(ctx, project)["id"]
        enforce_external_project_scope(ctx, pid, external_project)
        scope = await asyncio.to_thread(read_scope, ctx, pid, worktree, session_id)
        held = await asyncio.to_thread(_session_held_classes, ctx, session_id)
        return await asyncio.to_thread(build_brief, ctx.store, pid, scope, held_classes=held or None)

    @app.get("/checks", dependencies=auth)
    async def checks(
        project: str,
        task_id: str | None = None,
        worktree: str | None = None,
        session_id: str | None = None,
        external_project: str | None = Header(default=None, alias="X-Cairnmind-External-Project"),
    ) -> dict[str, Any]:
        from cairnmind.memory.memory_egress import Gate, check_run_held
        from cairnmind.memory.verification import recover_interrupted_runs, verification_status

        pid = resolve_project(ctx, project)["id"]
        enforce_external_project_scope(ctx, pid, external_project)
        scope = await asyncio.to_thread(read_scope, ctx, pid, worktree, session_id)
        await asyncio.to_thread(recover_interrupted_runs, ctx.store, ctx.settings)
        check_where: dict[str, Any] = {"project_id": pid}
        if task_id:
            check_where["task_id"] = task_id
        if scope:
            check_where["worktree"] = scope
        fields = (
            "id",
            "project_id",
            "task_id",
            "profile_id",
            "profile_source_id",
            "worktree",
            "outcome",
            "passed",
            "returncode",
            "started_at",
            "ended_at",
            "duration_seconds",
            "source_ids",
            "reasons",
            "profile_hash",
            "task_definition_hash",
            "origin",
        )

        def _read_checks() -> dict[str, Any]:
            held_classes: tuple[str, ...] = ()
            if session_id:
                session = ctx.sessions._session(session_id)
                held_classes = tuple(session.get("held_classes") or ())
            gate = Gate(ctx.store, frozenset(held_classes)) if held_classes else None

            task: TaskRecord | dict[str, Any] | None = None
            if task_id:
                task = db_find_one(
                    ctx.store,
                    "records",
                    {"id": task_id, "project_id": pid, "kind": "task"},
                )
                if not task or (gate is not None and gate.record_held(task)):
                    raise ValueError("Task does not exist in this project")
                if scope:
                    from cairnmind.memory.memory_paths import (
                        bound_metadata,
                        foreign_memory_bindings,
                        imported_source_ids,
                        memory_bindings,
                        record_is_imported,
                    )

                    _, canon_scope, roots_scope = ctx.retriever._scope(pid, scope)
                    all_b = memory_bindings(ctx.store, pid)
                    eff_b = (
                        all_b
                        if (all_b and record_is_imported(task, imported_source_ids(ctx.store, pid)))
                        else foreign_memory_bindings(ctx.store, pid, bindings=all_b, registered_roots=roots_scope)
                    )
                    if not ctx.retriever._matches_scope(
                        bound_metadata(ctx.store, pid, task.get("metadata"), bindings=eff_b),
                        canon_scope,
                        roots_scope,
                    ):
                        raise ValueError("Task does not exist in this project")

            rows: Sequence[CheckRunRecord | Mapping[str, Any]] = db_find(
                ctx.store,
                "check_runs",
                check_where,
                order_by=[desc("ended_at"), asc("id")],
                limit=100,
            )
            if gate is not None:
                allowed_tids: set[str] | None = None
                if not task_id and rows:
                    tids = sorted({str(r["task_id"]) for r in rows if isinstance(r.get("task_id"), str) and r.get("task_id")})
                    task_rows = (
                        db_find(ctx.store, "records", [eq("project_id", pid), eq("kind", "task"), is_in("id", tids)])
                        if tids
                        else []
                    )
                    gate.prime(task_rows)
                    allowed_tids = {str(t["id"]) for t in task_rows if not gate.record_held(t)}

                hidden_run_ids: set[str] = set()
                filtered: list[CheckRunRecord | Mapping[str, Any]] = []
                for row in rows:
                    row_tid = row.get("task_id")
                    if allowed_tids is not None and row_tid and row_tid not in allowed_tids:
                        if row.get("id"):
                            hidden_run_ids.add(str(row["id"]))
                        continue
                    if check_run_held(gate, row):
                        if row.get("id"):
                            hidden_run_ids.add(str(row["id"]))
                        continue
                    filtered.append(row)
                rows = filtered
            else:
                hidden_run_ids = set()

            def _code_str(row: CheckRunRecord | Mapping[str, Any], field: str) -> str | None:
                for side in ("code_after", "code_before"):
                    block = row.get(side)
                    if isinstance(block, Mapping):
                        value = block.get(field)
                        if isinstance(value, str) and value:
                            return value
                return None

            out_fields = tuple(f for f in fields if f != "profile_source_id")
            result: dict[str, Any] = {
                "checks": [
                    {
                        **{key: row.get(key) for key in out_fields if key in row},
                        "head": _code_str(row, "head"),
                        "manifest_hash": _code_str(row, "manifest_hash"),
                    }
                    for row in rows
                ]
            }
            if task is not None:
                verif = verification_status(ctx.store, task, scope, gate=gate)
                if hidden_run_ids:
                    if isinstance(verif.get("run_ids"), list):
                        verif["run_ids"] = [rid for rid in verif["run_ids"] if rid not in hidden_run_ids]
                    if verif.get("run_id") in hidden_run_ids:
                        verif["run_id"] = None
                    if isinstance(verif.get("criteria"), list):
                        for crit in verif["criteria"]:
                            if isinstance(crit, dict) and crit.get("run_id") in hidden_run_ids:
                                crit["run_id"] = None
                result["verification"] = verif
            if gate is not None and (hb := gate.summary()) is not None:
                result["held_back"] = hb
            return result

        return await asyncio.to_thread(_read_checks)

    @app.post("/ask", dependencies=auth)
    async def ask(
        body: AskBody,
        background: BackgroundTasks,
        external_project: str | None = Header(default=None, alias="X-Cairnmind-External-Project"),
    ) -> dict[str, Any]:
        from cairnmind.agents import knowledge_mode
        from cairnmind.agents.answer_contract import prepare_answer_schema
        from cairnmind.memory.verification import capture_code_state, load_profiles
        from cairnmind.scip.ingest import index_pending_sources, index_project_if_changed

        ask_started = time.monotonic()
        pid = resolve_project(ctx, body.project)["id"]
        enforce_external_project_scope(ctx, pid, external_project)
        answer_schema = prepare_answer_schema(body.answer_schema)
        contract_key = json.dumps(answer_schema, sort_keys=True, separators=(",", ":"))
        scope = await asyncio.to_thread(read_scope, ctx, pid, body.worktree, body.session_id)
        session_held = await asyncio.to_thread(_session_held_classes, ctx, body.session_id)
        also_held = frozenset(body.held_classes or ()) | session_held
        if not ctx.models_on:
            # No model is asked; full-text matches, never an answer: not cached, logged or evaluated (#274).
            indexed = await asyncio.to_thread(index_project_if_changed, ctx.store, pid)
            pending = await asyncio.to_thread(index_pending_sources, ctx.store)
            try:
                found = await asyncio.wait_for(
                    ctx.inference.submit(
                        lambda: knowledge_mode.text_matches(ctx.agent, pid, body.question, scope, also_held)
                    ),
                    timeout=ctx.settings.ask_timeout + 5,
                )
            except TimeoutError:  # bounded as the models path is; the timeout is said, not hidden
                found = {
                    "matches": [],
                    "held_back": None,
                    "left_out": False,
                    "timed_out": True,
                    "warnings": [],
                    "elapsed_seconds": ctx.settings.ask_timeout + 5,
                }
            res_unavail = knowledge_mode.unavailable_answer(found, [*indexed.get("errors", []), *pending.get("errors", [])])
            _record_ask_obs(ctx, pid, res_unavail, time.monotonic() - ask_started)
            return res_unavail
        keep = body.log if body.log is not None else getattr(ctx.settings, "answer_log", False) is True
        code_state: dict[str, Any] = {}

        def code_identity() -> tuple[str, tuple[tuple[str, str], ...]] | None:
            try:
                profiles = load_profiles(ctx.store, pid, scope)
                inputs = sorted({path for profile in profiles.values() for path in profile["extra_inputs"]})
                code = capture_code_state(ctx.store, pid, scope, inputs)
                code_state.update(code)
                if code["status"] != "fresh":
                    return None
                return code["fingerprint"], tuple(sorted((name, p["hash"]) for name, p in profiles.items()))
            except (ValueError, OSError):
                return None

        identity = await asyncio.to_thread(code_identity)
        # An unchanged tree is not indexed again (the code identity above still hashes the
        # worktree); the cache stamp below is a counter, not a scan.
        indexed = await asyncio.to_thread(index_project_if_changed, ctx.store, pid)
        index_errors = indexed.get("errors", [])
        pending = await asyncio.to_thread(index_pending_sources, ctx.store)
        index_errors.extend(pending.get("errors", []))
        env_verifier = (env_value("VERIFIER") or "").strip().lower()
        verifier = body.verifier or ("nli" if env_verifier == "nli" else "llm")
        stamp = await asyncio.to_thread(ctx.store.cache_stamp, pid)
        key = (pid, body.question, scope, stamp, identity, contract_key, also_held, verifier)
        hit = ctx.cache.get(key)
        if hit and identity is not None and not index_errors and time.monotonic() - hit[0] < 60:
            if keep:
                background.add_task(
                    log_answer, ctx, pid, body, scope, answer_schema, code_state, {**hit[1], "cached": True}
                )
            cached_result = {**hit[1], "cached": True}
            _record_ask_obs(ctx, pid, cached_result, time.monotonic() - ask_started)
            return cached_result
        try:
            result = await asyncio.wait_for(
                ctx.inference.submit(
                    lambda: ctx.agent.ask(
                        pid,
                        body.question,
                        worktree=scope,
                        answer_schema=answer_schema,
                        also_held=also_held,
                        verifier=verifier,
                    ),
                    priority=0,
                ),
                timeout=ctx.settings.ask_timeout + 5,
            )
        except TimeoutError:
            result = {
                "status": "partial",
                "answer": "Waiting for the local agent timed out.",
                "sources": [],
                "unknowns": ["The queue or the analysis exceeded the time limit."],
                "freshness": {},
                "elapsed_seconds": ctx.settings.ask_timeout + 5,
                "cached": False,
                "diagnostics": {
                    "stage": "ask",
                    "code": "queue_timeout",
                    "budget": {"timeout_seconds": ctx.settings.ask_timeout + 5},
                },
            }
            if keep:
                background.add_task(log_answer, ctx, pid, body, scope, answer_schema, code_state, result)
            _record_ask_obs(ctx, pid, result, time.monotonic() - ask_started)
            return result
        if index_errors:
            result["unknowns"] = [*result.get("unknowns", []), *map(str, index_errors[:5])]
            result.setdefault("freshness", {}).setdefault("warnings", []).extend(map(str, index_errors[:5]))
            if result.get("status") == "complete":
                result["status"] = "partial"
        if result.get("status") == "complete" and identity is not None:
            if len(ctx.cache) >= 128:
                ctx.cache.pop(next(iter(ctx.cache)))
            ctx.cache[key] = (time.monotonic(), result)
        if keep:
            background.add_task(
                log_answer, ctx, pid, body, scope, answer_schema, code_state, {**result, "cached": False}
            )
        final_result = {**result, "cached": False}
        _record_ask_obs(ctx, pid, final_result, time.monotonic() - ask_started)
        return final_result

    @app.post("/remember", dependencies=auth)
    async def remember(body: RememberBody) -> Any:
        from cairnmind.memory.remember_input import external_report_source, record_error

        error = record_error(body.record)
        if error:
            # A plain 400: the word-based mapping of ValueError would read a named field as a conflict. Marked,
            # so that the built-in agent hands the model which field is wrong (#240).
            return JSONResponse(status_code=400, content={"detail": error, "refusal": "record"})
        pid = resolve_project(ctx, body.project)["id"]

        def save(scope: str | None) -> MemoryRecord:
            record = dict(body.record)
            if scope:
                requested = record.get("worktree")
                if requested is not None and not isinstance(requested, str):
                    raise ValueError("worktree must be a string")
                if requested and not same_path(requested, scope):
                    raise ValueError("resume_required: completion scope differs from session")
                record["worktree"] = scope
            elif isinstance(record.get("worktree"), str) and record["worktree"]:
                record["worktree"] = str(canonical_disk_path(record["worktree"]))
            sources = body.sources
            if not sources and (ctx.store.current_origin() or {}).get("origin_client") == "external":
                # An external session has no archived conversation to cite (README, external sessions).
                sources = [external_report_source(ctx.store, pid, record)]
            return ctx.store.remember(pid, record, sources)

        from cairnmind.memory.verification import completion_preflight_for_record

        def _preflight_record(pre_scope: str | None) -> AbstractContextManager[Any]:
            req_wt = body.record.get("worktree")
            if pre_scope and req_wt and (not isinstance(req_wt, str) or not same_path(req_wt, pre_scope)):
                return nullcontext()
            return completion_preflight_for_record(
                ctx.store,
                pid,
                body.record,
                pre_scope or (req_wt if isinstance(req_wt, str) else None),
                sources=body.sources,
            )

        result = await asyncio.to_thread(
            write_scoped,
            ctx,
            pid,
            body.session_id,
            body.packet_id,
            save,
            before_tx=_preflight_record,
        )
        ctx.cache.clear()
        obs = _obs(ctx)
        if obs is not None and isinstance(result, dict):
            obs.inc("store", "cairnmind_store_operations_total", operation="remember", backend=ctx.active_backend_label(), outcome="ok")
            obs.log("store", "record_remembered", project_id=pid, record_id=result.get("id"), kind=result.get("kind"), status=result.get("status"))
        return await asyncio.to_thread(with_dropped, ctx, result) if body.name_dropped else result

    @app.post("/findings", dependencies=auth)
    async def finding(body: FindingBody, request: Request) -> dict[str, Any]:
        """A finding with a source created here, so it cannot claim another origin's id.

        Without a session it is a person's own write (origin workspace_form); with one, it is the
        session's (origin session_finding), after the same resume gate as /remember.
        """
        from cairnmind.memory.findings import finding_error, key_error, save_finding

        if not body.session_id:
            # The workspace form is a person's act (#214): it needs the open workspace's key, and nothing is written
            # without it, a proposed finding included.
            await person_proof.require(request, ctx.settings)
        selected = resolve_project(ctx, body.project)
        pid = selected["id"]
        error = finding_error(body.content, body.kind, body.status) or key_error(body.key)
        if error:
            raise ValueError(error)

        def run_save() -> dict[str, Any]:
            pre_root: str | None = None
            pre_context: dict[str, Any] | None = None
            if not body.session_id:
                from cairnmind.memory.memory_acts import act_context
                pre_requested = selected_memory_scope(pid, body.worktree, None) or selected["root"]
                pre_rows = db_find(ctx.store, "project_roots", {"project_id": pid}, columns=["path"])
                pre_root = match_registered_root(pre_requested, [row["path"] for row in pre_rows])
                if pre_root is None:
                    raise ValueError("A finding needs a registered project worktree")
                pre_context = act_context(ctx.store, pid, pre_root)

            def save(scope: str | None) -> dict[str, Any]:
                # write_scoped calls this only after an acknowledged session check when a session is named.
                # The worktree only checks that the caller's view is genuine; the finding is project-wide.
                requested = selected_memory_scope(pid, body.worktree, scope) or selected["root"]
                rows = db_find(ctx.store, "project_roots", {"project_id": pid}, columns=["path"])
                root = match_registered_root(requested, [row["path"] for row in rows])
                if root is None:
                    raise ValueError("A finding needs a registered project worktree")
                if pre_root is not None and not same_path(root, pre_root):
                    raise ValueError("Registered project roots changed; retry")
                return save_finding(
                    ctx.store,
                    pid,
                    body.key,
                    body.content,
                    body.kind,
                    body.status,
                    session_id=body.session_id or None,
                    worktree=root,
                    context=pre_context,
                )

            return write_scoped(ctx, pid, body.session_id, body.packet_id, save)

        result = await asyncio.to_thread(run_save)
        ctx.cache.clear()
        obs = _obs(ctx)
        if obs is not None and isinstance(result, dict):
            obs.inc("store", "cairnmind_store_operations_total", operation="finding", backend=ctx.active_backend_label(), outcome="ok")
            obs.log("acts" if not body.session_id else "store", "finding_saved", project_id=pid, record_id=result.get("id"), kind=result.get("kind"), status=result.get("status"))
        return result

    @app.post("/checkpoint", dependencies=auth)
    async def checkpoint(body: CheckpointBody) -> dict[str, Any]:
        pid = resolve_project(ctx, body.project)["id"]
        result = await asyncio.to_thread(
            write_scoped,
            ctx,
            pid,
            body.session_id,
            body.packet_id,
            lambda scope: ctx.store.checkpoint(pid, body.state, worktree=scope),
        )
        ctx.cache.clear()
        obs = _obs(ctx)
        if obs is not None and isinstance(result, dict):
            obs.inc("store", "cairnmind_store_operations_total", operation="checkpoint", backend=ctx.active_backend_label(), outcome="ok")
            obs.log("store", "checkpoint_saved", project_id=pid, record_id=result.get("id"))
        return await asyncio.to_thread(with_dropped, ctx, result) if body.name_dropped else result


def register_all_routes(app: FastAPI, ctx: ServiceContext) -> None:
    """Register all middleware, exception handlers, domain routes, and read-only sub-apps."""
    auth = make_auth_dependency(ctx)
    register_middleware_and_handlers(app, ctx)
    register_admin_routes(app, ctx, auth)
    register_project_routes(app, ctx, auth)
    register_memory_routes(app, ctx, auth)
    register_plan_routes(app, ctx, auth)
    register_session_routes(app, ctx, auth)
    register_core_routes(app, ctx, auth)

    from cairnmind.terminal.inspector_api import attach_inspector_routes
    from cairnmind.ui.ui_server import attach_ui_routes

    attach_inspector_routes(app, ctx.store, ctx.settings)
    # Main service mounts UI routes strictly read-only so service-token-only callers can never bypass person_proof.
    attach_ui_routes(app, ctx.store, ctx.settings, dependencies=auth, read_only=True)
