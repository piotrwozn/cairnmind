"""In-memory typed SSE event bus and audit ring buffer for the web UI."""
from __future__ import annotations

import asyncio
import threading
from collections import deque
from contextlib import suppress
from copy import deepcopy
from typing import Any, Literal
from uuid import uuid4

from cairnmind.ui.schemas import utc_now as _utc_now

MAX_BUS_EVENTS = 250

UiEventType = Literal[
    "state.updated",
    "session.ack",
    "evidence.stale",
    "mcp.write.accepted",
    "mcp.write.rejected",
    "repo_fingerprint_changed",
    "reindex.progress",
    "plan.conflict",
]


class UiEventBus:
    """In-memory typed SSE fan-out ring buffer for UI events and live MCP audit signals."""

    def __init__(self, maxlen: int = MAX_BUS_EVENTS) -> None:
        self._lock = threading.Lock()
        self._events: deque[tuple[str | None, dict[str, Any]]] = deque(maxlen=maxlen)
        self._audit: deque[tuple[str | None, dict[str, Any]]] = deque(maxlen=maxlen)
        self._seq = 0
        self._subscribers: dict[tuple[asyncio.AbstractEventLoop, asyncio.Queue], str | None] = {}

    def publish(
        self,
        event_type: UiEventType,
        payload: dict[str, Any],
        *,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            envelope = {
                "id": f"ui-{self._seq}",
                "seq": self._seq,
                "type": event_type,
                "timestamp": _utc_now(),
                "payload": deepcopy(payload),
            }
            self._events.append((project_id, envelope))
            subs = [
                token
                for token, sub_pid in self._subscribers.items()
                if project_id is None or sub_pid is None or sub_pid == project_id
            ]
        for loop, queue in subs:
            if not loop.is_closed():
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(self._enqueue, queue, envelope)
        return envelope

    @staticmethod
    def _enqueue(queue: asyncio.Queue, envelope: dict[str, Any]) -> None:
        if queue.full():
            with suppress(asyncio.QueueEmpty):
                queue.get_nowait()
        with suppress(asyncio.QueueFull):
            queue.put_nowait(envelope)

    def record_audit(
        self,
        entry: dict[str, Any],
        *,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        effective_pid = project_id if project_id is not None else entry.get("project_id")
        item = {
            "id": entry.get("id") or f"aud-{uuid4().hex[:8]}",
            "timestamp": entry.get("timestamp") or _utc_now(),
            **entry,
        }
        with self._lock:
            self._audit.appendleft((effective_pid if isinstance(effective_pid, str) else None, item))
        event_type: UiEventType = (
            "mcp.write.accepted" if item.get("verdict") == "ACCEPTED" else "mcp.write.rejected"
        )
        self.publish(
            event_type,
            {
                "audit_id": item["id"],
                "session_id": item.get("session_id"),
                "client": item.get("client"),
                "mcp_tool": item.get("mcp_tool"),
                "verdict": item.get("verdict"),
                "reason_code": item.get("reason_code"),
                "message": item.get("message"),
                "target_id": item.get("target_id"),
                "entry": item,
            },
            project_id=effective_pid if isinstance(effective_pid, str) else None,
        )
        return item

    def recent_audit(self, limit: int = 100, *, project_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if project_id is None:
                return [item for _, item in list(self._audit)[:limit]]
            return [
                item
                for entry_pid, item in self._audit
                if entry_pid is None or entry_pid == project_id
            ][:limit]

    def recent_events(self, limit: int = 50, *, project_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if project_id is None:
                return [env for _, env in self._events][-limit:]
            return [
                env
                for ev_pid, env in self._events
                if ev_pid is None or ev_pid == project_id
            ][-limit:]

    def subscribe(self, *, project_id: str | None = None) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=128)
        token = (loop, queue)
        with self._lock:
            self._subscribers[token] = project_id
        return token

    def unsubscribe(self, token: tuple[asyncio.AbstractEventLoop, asyncio.Queue]) -> None:
        with self._lock:
            self._subscribers.pop(token, None)
