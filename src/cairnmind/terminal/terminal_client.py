"""Private local broker client shared by terminal panels and raw pane bridges.

Credentials live only in memory. Neither a display URL nor a browser is needed.
"""
from __future__ import annotations

import asyncio
import json as jsonlib
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from cairnmind.config import tls_verify
from cairnmind.pal.service_token import foreign_service, foreign_service_text, refused_token
from cairnmind.pal.url_paths import safe_path_segment, validate_relative_api_path
from cairnmind.terminal import person_proof


class BrokerError(ValueError):
    foreign: dict[str, Any] | None = None  # {"url", "data_dir"} when the service refused this directory's token (service_token)

    def __init__(self, status_code, detail):
        self.status_code = status_code
        self.detail = detail
        super().__init__(f"Broker {status_code}: {detail}")


class BrokerUnreachable(BrokerError):
    """The request got no answer (connection lost, timeout): nothing is known about its outcome."""


class BrokerClient:
    def __init__(self, settings, ensure=False, *, transport=None, async_transport=None):
        self.settings = settings
        self._lock = threading.RLock()
        self._client: httpx.Client | None = None
        self._url: str | None = None
        self._csrf: str | None = None
        self._transport = transport
        self._async_transport = async_transport if async_transport is not None else transport
        self._allow_start = False
        if ensure:
            self.ensure()

    @staticmethod
    def _validated(status):
        if not status.get("available") or not status.get("version_matches", True):
            raise BrokerError(503, "The local broker is unavailable or needs a restart.")
        url = status.get("url", "")
        parsed = urlparse(url)
        if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port
                or parsed.username or parsed.password or parsed.path not in {"", "/"}
                or parsed.query or parsed.fragment):
            raise BrokerError(503, "The local broker address is invalid.")
        return url.rstrip("/")

    def _connect(self, status):
        url = self._validated(status)
        if self._client is None or self._url != url:
            if self._client is not None:
                self._client.close()
            self._client = httpx.Client(base_url=url, timeout=20, trust_env=False, transport=self._transport,
                                       verify=tls_verify(url))
            self._url, self._csrf = url, None
        if self._csrf is None:
            self._authenticate()

    def ensure(self):
        from cairnmind.terminal.cockpit import ensure_cockpit
        with self._lock:
            try:
                status = ensure_cockpit(self.settings)
                self._allow_start = True
                self._connect(status)
                return status
            except httpx.HTTPError:
                raise BrokerError(503, "The local broker does not answer.") from None

    def _existing(self):
        from cairnmind.terminal.cockpit import cockpit_status
        self._connect(cockpit_status(self.settings))

    @staticmethod
    def _decode(response):
        try:
            value = response.json()
        except ValueError:
            raise BrokerError(response.status_code, "The local broker gave an invalid answer.") from None
        if response.is_error:
            detail = value.get("detail", "The request was refused.") if isinstance(value, dict) else "The request was refused."
            raise BrokerError(response.status_code, str(detail)[:2000])
        return value

    def _authenticate(self):
        client = self._client
        url = self._url
        if client is None or url is None:
            raise BrokerError(503, "The local broker is not connected.")
        # The CLI control endpoint deliberately receives no Origin header.
        try:
            ticket_response = client.post("/_control/ticket", timeout=5,
                headers={"Authorization": f"Bearer {self.settings.token}"})
        except httpx.HTTPError:
            raise BrokerError(503, "The local session could not be authenticated.") from None
        ticket = self._decode(ticket_response)
        if not isinstance(ticket, dict) or not isinstance(ticket.get("ticket"), str):
            raise BrokerError(503, "The local session ticket is invalid.")
        try:
            session_response = client.post("/auth/exchange", timeout=5,
                json={"ticket": ticket["ticket"]}, headers={"Origin": url})
        except httpx.HTTPError:
            raise BrokerError(503, "The local session could not be authenticated.") from None
        session = self._decode(session_response)
        if not isinstance(session, dict) or not isinstance(session.get("csrf"), str):
            raise BrokerError(503, "The local session is invalid.")
        self._csrf = session["csrf"]

    def _ready(self):
        if self._client is None:
            self._existing()

    def connect(self):
        """Find and authenticate the broker without sending a request, so a caller can tell a
        failure that happened before its request from one that happened after."""
        with self._lock:
            self._ready()
            if self._csrf is None:
                self._authenticate()

    def request(self, method, path, *, params=None, json=None, timeout=20):
        if not isinstance(path, str) or not (path.startswith("/api/") or path == "/auth/session"):
            raise ValueError("Broker request requires a relative API path")
        validate_relative_api_path(path, allow_query=True)
        if isinstance(params, dict):
            # Optional filters are absent, not explicit empty identifiers.
            # False, zero, empty strings and JSON nulls retain their meaning.
            params = {key: value for key, value in params.items() if value is not None}
        proof = {}
        if method.upper() == "POST" and person_proof.PERSON_BROKER_PATH.fullmatch(path):
            # A person's act: the workspace's key, read for this request and kept nowhere (#214).
            proof = person_proof.workspace_headers(self.settings)
        with self._lock:
            self._ready()
            client = self._client
            url = self._url
            if client is None or url is None:
                raise BrokerError(503, "The local broker is not connected.")
            for attempt in range(2):
                headers: dict[str, str] = {"Origin": url, "X-CSRF-Token": self._csrf or "", **proof}
                try:
                    response = client.request(method, path, params=params, json=json, timeout=timeout,
                        headers=headers)
                except httpx.HTTPError:
                    # Never retry a mutation after a transport error: its
                    # outcome may already have committed on the server.
                    raise BrokerUnreachable(503, "The connection to the local broker was interrupted.") from None
                # A refusal of the service's token is not an expired broker session: no new session for it.
                if response.status_code == 401 and attempt == 0 and not refused_token(401, response.text):
                    self._authenticate()
                    continue
                try:
                    return self._decode(response)
                except BrokerError as exc:
                    # Only a service not started or matched by instance id here (ensure): after that match a 401 is
                    # this directory's own service with a changed token, as in the command line.
                    if self._allow_start or not refused_token(exc.status_code, exc.detail):
                        raise
                    error = BrokerError(401, foreign_service_text(self.settings))
                    error.foreign = foreign_service(self.settings)
                    raise error from None
            raise BrokerError(503, "The local broker did not answer.")

    def _session(self, renew=False) -> tuple[str, dict[str, str]]:
        with self._lock:
            self._ready()
            if renew:
                self._authenticate()
            client = self._client
            url = self._url
            if client is None or url is None:
                raise BrokerError(503, "The local broker is not connected.")
            cookie = "; ".join(f"{key}={value}" for key, value in client.cookies.items())
            return url, {"Cookie": cookie, "Origin": url, "X-CSRF-Token": self._csrf or ""}

    def reconnect(self):
        with self._lock:
            self._csrf = None
            if self._allow_start:
                return self.ensure()
            self._existing()

    @asynccontextmanager
    async def terminal(self, run_id, generation):
        # Only run identity is in the URL. Session/CSRF credentials are headers.
        if not isinstance(run_id, str) or not run_id or not all(c.isalnum() or c in "_-" for c in run_id):
            raise ValueError("Invalid native run ID")
        if type(generation) is not int or generation < 1:
            raise ValueError("Invalid native generation")
        websocket = None
        for attempt in range(2):
            url, headers = await asyncio.to_thread(self._session, attempt == 1)
            endpoint = (url.replace("http://", "ws://", 1) + "/api/client-runs/"
                        + safe_path_segment(run_id, "run_id") + "/terminal?" + urlencode({"generation": generation}))
            try:
                websocket = await connect(endpoint, additional_headers=headers, proxy=None,
                    max_size=256 * 1024, max_queue=16, open_timeout=10, close_timeout=3)
                break
            except InvalidStatus as exc:
                if attempt or exc.response.status_code not in {401, 403}:
                    raise BrokerError(exc.response.status_code, "The terminal refused the local session or generation.") from None
        try:
            yield websocket
        finally:
            if websocket is not None:
                await websocket.close()

    @staticmethod
    def _cursor(after):
        if isinstance(after, dict):
            return f"{after.get('epoch')}:{after.get('seq')}"
        return str(after) if after is not None else None

    async def events(self, after=None, project=None) -> AsyncIterator[dict[str, Any]]:
        cursor = self._cursor(after)
        while True:
            try:
                url, headers = await asyncio.to_thread(self._session)
                if cursor:
                    headers["Last-Event-ID"] = cursor
                async with (
                    httpx.AsyncClient(base_url=url, transport=self._async_transport, trust_env=False,
                        timeout=httpx.Timeout(10, read=None), verify=tls_verify(url)) as client,
                    client.stream("GET", "/api/events", headers=headers,
                                  params={"project": project} if project else {}) as response,
                ):
                    if response.status_code == 401:
                        await asyncio.to_thread(self._session, True)
                        continue
                    if response.is_error:
                        raise BrokerError(response.status_code, "The event stream is unavailable.")
                    event, data, identifier = "message", [], None
                    size = 0
                    async for line in response.aiter_lines():
                        size += len(line)
                        if size > 256 * 1024:
                            raise BrokerError(503, "The event exceeds the size limit.")
                        if not line:
                            if data:
                                raw = "\n".join(data)
                                try:
                                    value = jsonlib.loads(raw)
                                except ValueError:
                                    value = raw
                                if identifier:
                                    cursor = identifier
                                yield {"event": event, "data": value, "id": identifier}
                            event, data, identifier, size = "message", [], None, 0
                        elif not line.startswith(":"):
                            field, _, value = line.partition(":")
                            value = value.removeprefix(" ")
                            if field == "event":
                                event = value
                            elif field == "data":
                                data.append(value)
                            elif field == "id" and "\0" not in value:
                                identifier = value
            except asyncio.CancelledError:
                raise
            except (OSError, ValueError, httpx.HTTPError):
                yield {"event": "unavailable", "data": {"reason": "broker"}, "id": cursor}
                with suppress(OSError, ValueError, httpx.HTTPError):
                    await asyncio.to_thread(self.reconnect)
            await asyncio.sleep(1)

    def close(self):
        with self._lock:
            if self._client is not None:
                self._client.close()
            self._client, self._csrf = None, None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
