"""ArcadeDB HTTP DAL: native SQL, graph records and server-side transactions.

Credentials are never interpolated into SQL, URLs or errors. Where the password comes from and which
addresses are allowed is decided in database_credentials.
"""
from __future__ import annotations

import os
import ssl
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from urllib.parse import quote

import h11
import httpcore
import httpx

from cairnmind.config import Settings
from cairnmind.pal.url_paths import validate_relative_api_path
from cairnmind.storage import connect_messages
from cairnmind.storage.database_credentials import DATABASE_NAME, problem, require_safe_database, tls_context
from cairnmind.storage.database_mode import connect_only, missing_database, sign_in_refused, unavailable
from cairnmind.storage.said import Said

REQUEST_TIMEOUT = 30  # seconds the client waits for the answer to one request
# A commit is the one request whose work grows with what the transaction changed. The transactions of a restore and
# its undo (restore_staged) are bounded to 5 seconds of work as well as to rows and bytes, and a commit given up on
# is the case in which nobody knows whether it was applied, so they alone wait four times as long (#362).
RESTORE_COMMIT_TIMEOUT = 120


class ArcadeError(RuntimeError):
    """The local ArcadeDB engine rejected or could not execute an operation."""

    def __init__(self, message: str, *, status_code: int | None = None, exception_name: str = "", exception_args: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.exception_name = exception_name
        # The engine's `exceptionArgs`, kept in production mode too, where `detail` is left out: for a duplicated
        # key it is "INDEX|[key]|RID" (the key itself concealed there), so it is what names the index (#455).
        self.exception_args = exception_args


class _Connections:
    """The HTTP connections of one database client and of its transactions, kept open between requests.

    Opening a connection for every request cost more than the request itself. The pool is safe to use
    from several threads. A process that was forked makes its own, so no socket is shared across processes.
    """

    def __init__(self, base_url: str, auth: tuple[str, str], transport: httpx.BaseTransport | None,
                 verify: ssl.SSLContext | bool = False):
        self._base_url, self._auth, self._transport, self._verify = base_url, auth, transport, verify
        self._lock = threading.Lock()
        self._client: httpx.Client | None = None
        self._pid: int | None = None

    def client(self) -> httpx.Client:
        with self._lock:
            if self._client is None or self._pid != os.getpid():
                # For https, verify is a context that checks the certificate and the host name, always.
                # For http, which the caller allows only on loopback, no TLS peer exists: verify=False
                # only skips loading authorities that would never be used. Redirects are never followed.
                if self._transport is not None:
                    self._client = httpx.Client(base_url=self._base_url, auth=self._auth, verify=self._verify,
                                                follow_redirects=False, trust_env=False, transport=self._transport)
                else:
                    self._client = httpx.Client(base_url=self._base_url, auth=self._auth, verify=self._verify,
                                                follow_redirects=False, trust_env=False)
                self._pid = os.getpid()
            return self._client

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
            if client is not None and self._pid == os.getpid():
                client.close()

    def __del__(self) -> None:
        with suppress(OSError, RuntimeError, AttributeError, TypeError, httpx.HTTPError):
            # nothing useful can be done while an object is collected
            self.close()


def _certificate_refused(exc: BaseException) -> bool:
    """Whether a connection failed because the server's certificate was not trusted."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(current):
            return True
        current = current.__cause__ or current.__context__
    return False


class ArcadeClient:
    def __init__(self, settings: Settings, *, session_id: str | None = None,
                 transport: httpx.BaseTransport | None = None, _connections: _Connections | None = None,
                 administrator: bool = False):
        """``administrator`` is only for ``cairnmind db create-user``: root, once, over https, on any host."""
        parsed = httpx.URL(settings.arcade_url)
        # The rules of #72: http only on loopback, https with verification anywhere, and on another host
        # neither root nor a password from config.json. The message says which rule was broken.
        refused = problem(replace(settings, arcade_user="cairnmind") if administrator else settings)
        if refused:
            raise ValueError(refused)
        if not isinstance(settings.arcade_database, str) or not DATABASE_NAME.fullmatch(settings.arcade_database):
            raise ValueError("Invalid ArcadeDB database name")
        # Bind credentials and endpoint for this client and its transactions.
        # Mutating the caller's settings must not redirect an existing session.
        self.settings = replace(settings)
        self._base_url = str(parsed).rstrip("/")
        self._parsed_base = httpx.URL(self._base_url)
        self._administrator = bool(administrator)
        self.database = settings.arcade_database
        self.session_id = session_id
        self.transport = transport
        self._command_timeout = REQUEST_TIMEOUT
        self._connections = _connections or _Connections(
            self._base_url, (self.settings.arcade_user, self.settings.arcade_password), transport,
            tls_context(settings) if parsed.scheme == "https" else False)

    def close(self) -> None:
        """Close the kept connections. The client stays usable: the next request opens a new one."""
        self._connections.close()

    def _request(self, method: str, path: str, *, timeout: float = REQUEST_TIMEOUT, **kwargs) -> httpx.Response:
        if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
                or "\\" in path or any(ord(char) < 32 for char in path)):
            raise ValueError("ArcadeDB requests require a relative endpoint path")
        if any(marker in path for marker in ("?", "#", ":", "@")):
            target = httpx.URL(path)
            base = getattr(self, "_parsed_base", None) or httpx.URL(self._base_url)
            resolved = base.join(target)
            if (target.scheme or target.host or target.fragment
                    or (resolved.scheme, resolved.host, resolved.port) != (base.scheme, base.host, base.port)):
                raise ValueError("ArcadeDB requests must stay on the configured HTTP origin")
        validate_relative_api_path(path, allow_query=True)
        if kwargs.pop("follow_redirects", False) is not False:
            raise ValueError("ArcadeDB redirects are not permitted")
        headers = kwargs.pop("headers", {})
        if self.session_id:
            headers["arcadedb-session-id"] = self.session_id
        # A read outside a transaction may be sent once more when a kept connection turns out to be dead,
        # for example after the engine was restarted. A write is never repeated: it may have been applied.
        repeatable = not self.session_id and (method == "GET" or path.startswith("/api/v1/query/"))
        try:
            try:
                response = self._connections.client().request(method, path, headers=headers, timeout=timeout,
                                                              follow_redirects=False, **kwargs)
            except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError):
                if not repeatable:
                    raise
                # The pool drops the dead connection by itself; other threads keep theirs.
                response = self._connections.client().request(method, path, headers=headers, timeout=timeout,
                                                              follow_redirects=False, **kwargs)
            except (h11.ProtocolError, httpcore.ProtocolError):
                # An interrupted HTTP/1.1 cycle can leave h11/httpcore stuck in state=DONE on a pooled socket.
                self._connections.close()
                if not repeatable:
                    raise
                response = self._connections.client().request(method, path, headers=headers, timeout=timeout,
                                                              follow_redirects=False, **kwargs)
            # httpx binds a response's stream to the response, a reference cycle that only the garbage
            # collector frees: request and answer bodies would pile up between its runs (a restore sends
            # groups of rows, #219). The body is read and the stream closed already, so the cycle is cut.
            response.stream = httpx.ByteStream(response.content)
            if not response.is_success:
                error = {}
                try:
                    error = response.json()
                    if not isinstance(error, dict):
                        error = {}
                    message = error.get("detail") or error.get("error") or error.get("exception") or "query failed"
                except ValueError:
                    message = "invalid response"
                safe_message = str(message)
                if self.settings.arcade_password:
                    safe_message = safe_message.replace(self.settings.arcade_password, "[redacted]")
                safe_message = safe_message[:500]
                advice = None
                if response.status_code == 401 and not self._administrator:
                    if connect_only(self.settings):
                        # The usual first run of a connect-only installation (#68): the user does not exist yet.
                        advice = sign_in_refused(self.settings)
                    else:
                        from cairnmind.cli_cmds.first_start import (  # (#313)
                            FOREIGN_ENGINE,
                            OWN_ENGINE_REFUSED,
                        )
                        from cairnmind.storage.engine import own_engine_recorded
                        # Another data directory's engine is named only when this one's own is not the answer.
                        sentence = OWN_ENGINE_REFUSED if own_engine_recorded(self.settings) else FOREIGN_ENGINE
                        safe_message = (safe_message.rstrip(".") + ". "
                                        + sentence.format(url=self._base_url, data_dir=self.settings.data_dir))
                text = f"ArcadeDB HTTP {response.status_code}: {safe_message}"
                raise ArcadeError(Said.joined("", [text, advice]) if advice else text,
                                  status_code=response.status_code,
                                  exception_name=str(error.get("exception", "")),
                                  exception_args=str(error.get("exceptionArgs", "")))
            return response
        except (httpx.HTTPError, httpcore.ProtocolError, h11.ProtocolError) as exc:
            if _certificate_refused(exc):
                raise ArcadeError(Said(connect_messages.CERTIFICATE_REFUSED, url=self._base_url)) from None
            if connect_only(self.settings):
                # Never "start the engine": this installation starts none (#68).
                raise ArcadeError(unavailable(self.settings, type(exc).__name__)) from None
            raise ArcadeError(f"Local ArcadeDB is unavailable ({type(exc).__name__}); "
                              "run cairnmind engine status or cairnmind engine start") from None

    @staticmethod
    def _result(response: httpx.Response) -> list[dict]:
        if response.status_code == 204 or not response.content:
            return []
        try:
            data = response.json()
        except ValueError as exc:
            raise ArcadeError("ArcadeDB returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise ArcadeError("ArcadeDB returned an invalid envelope")
        result = data.get("result", [])
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            return [result]
        return [{"result": result}]

    def query(self, sql: str, params: dict | None = None) -> list[dict]:
        return self._result(self._request("POST", f"/api/v1/query/{quote(self.database)}",
            json={"language": "sql", "command": sql, "params": params or {}, "limit": -1}))

    @contextmanager
    def patient(self, seconds: float) -> Iterator[None]:
        """Commands wait ``seconds`` for their answer, for a statement that reads a whole table (an index build:
        the engine drops it when the client gives up). For a client that no other thread uses yet."""
        before, self._command_timeout = self._command_timeout, seconds
        try:
            yield
        finally:
            self._command_timeout = before

    def command(self, sql: str, params: dict | None = None) -> list[dict]:
        return self._result(self._request("POST", f"/api/v1/command/{quote(self.database)}", timeout=self._command_timeout,
            json={"language": "sql", "command": sql, "params": params or {}, "limit": -1}))

    def script(self, sql: str, params: dict | None = None) -> list[dict]:
        """Several statements separated by semicolons, in one request; the result is the last statement's."""
        return self._result(self._request("POST", f"/api/v1/command/{quote(self.database)}",
            json={"language": "sqlscript", "command": sql, "params": params or {}, "limit": -1}))

    def list_collections(self) -> set[str]:
        return {str(row.get("name")) for row in self.query("SELECT name FROM schema:types") if row.get("name")}

    def server_time_ms(self) -> int:
        rows = self.query("SELECT sysdate().asLong() AS milliseconds")
        milliseconds = rows[0]["milliseconds"] if rows else None
        if not isinstance(milliseconds, int) or isinstance(milliseconds, bool):
            raise ValueError("The database server gave no time; the writer row was not changed.")
        return milliseconds

    def _iter_backup_pages_fallback(
        self,
        collection: str,
        *,
        page_rows: int = 1000,
        page_bytes: int = 2 * 1024 * 1024,
    ) -> Iterator[str]:
        import gc

        from cairnmind.storage.sql import clean_row, json_text, quote_name
        limit, last = page_rows, None
        while True:
            rows = self.query(
                f"SELECT FROM {quote_name(collection)}"
                + (" WHERE @rid > :rid" if last else "")
                + f" ORDER BY @rid LIMIT {limit}",
                {"rid": last} if last else {},
            )
            size = 0
            for row in rows:
                text = json_text(clean_row(row))
                size += len(text)
                yield text
            if len(rows) < limit:
                return
            last = rows[-1]["@rid"]
            if not isinstance(last, str) or not last.startswith("#"):
                raise ValueError(f"ArcadeDB returned a row of {collection} without a record id")
            del rows
            gc.collect(0)
            limit = (
                max(1, limit // 2)
                if size > page_bytes
                else min(page_rows, limit * 2)
                if size < page_bytes // 4
                else limit
            )

    def _collection_buckets(self, collection: str) -> list[tuple[int, int]] | None:
        try:
            type_rows = self.query("SELECT buckets FROM schema:types WHERE name = :name", {"name": collection})
            bucket_names = type_rows[0].get("buckets") if type_rows else None
            if not isinstance(bucket_names, list) or not bucket_names:
                return None
            bucket_rows = self.query("SELECT name, fileId, records FROM schema:buckets")
        except Exception:
            return None
        meta = {
            str(row["name"]): (int(row["fileId"]), int(row.get("records") or 0))
            for row in bucket_rows
            if isinstance(row, dict) and row.get("name") is not None and row.get("fileId") is not None
        }
        resolved: list[tuple[int, int]] = []
        for bucket_name in bucket_names:
            entry = meta.get(str(bucket_name))
            if entry is None:
                return None
            resolved.append(entry)
        return resolved

    def iter_backup_pages(
        self,
        collection: str,
        *,
        page_rows: int = 1000,
        page_bytes: int = 2 * 1024 * 1024,
    ) -> Iterator[str]:
        """Every row of ``collection`` as canonical JSON text, streamed directly by bucket RID."""
        import gc

        from cairnmind.storage.sql import clean_row, json_text, quote_name

        if not self.query(f"SELECT @rid FROM {quote_name(collection)} LIMIT 1"):
            return

        buckets = self._collection_buckets(collection)
        if buckets is None:
            yield from self._iter_backup_pages_fallback(
                collection, page_rows=page_rows, page_bytes=page_bytes
            )
            return

        max_rows = max(1, min(page_rows, 1000))
        limit = max_rows
        for fid, expected_records in buckets:
            offset, seen, empty_streak = 0, 0, 0
            refreshed = False
            while True:
                if page_rows < 256:
                    span = limit
                elif empty_streak > 0 or seen >= expected_records:
                    span = min(max(limit, 256), 500)
                else:
                    span = limit
                rids = ",".join(f"#{fid}:{pos}" for pos in range(offset, offset + span))
                rows = self.query(f"SELECT FROM [{rids}]")
                offset += span
                if rows:
                    rows.sort(
                        key=lambda row: int(str(row.get("@rid", "#0:0")).split(":", 1)[1])
                        if isinstance(row.get("@rid"), str) and ":" in str(row.get("@rid"))
                        else 0
                    )
                    size = 0
                    for row in rows:
                        text = json_text(clean_row(row))
                        size += len(text)
                        yield text
                    seen += len(rows)
                    empty_streak = 0
                    del rows
                    gc.collect(0)
                    limit = (
                        max(1, limit // 2)
                        if size > page_bytes
                        else min(max_rows, limit * 2)
                        if size < page_bytes // 4
                        else limit
                    )
                else:
                    if seen >= expected_records:
                        break
                    empty_streak += span
                    if empty_streak >= 10_000:
                        if refreshed:
                            break
                        refreshed = True
                        try:
                            fresh = self.query(
                                "SELECT records FROM schema:buckets WHERE fileId = :fid",
                                {"fid": fid},
                            )
                            expected_records = int(fresh[0].get("records") or 0) if fresh else 0
                        except Exception:
                            break
                        empty_streak = 0
                        if seen >= expected_records:
                            break

    def server_info(self) -> dict:
        import sys
        # Windows loopback TCP SYN retries take ~2.0s before WSAECONNREFUSED arrives.
        return self._request("GET", "/api/v1/server?mode=basic", timeout=3.5 if sys.platform == "win32" else 2).json()

    def server_command(self, command: str) -> dict:
        verb = command.lstrip().lower()
        retries = 4 if verb.startswith(("create user ", "drop user ")) else 0
        for attempt in range(retries):
            try:
                return self._request("POST", "/api/v1/server", json={"command": command}).json()
            except ArcadeError as exc:
                if exc.status_code != 403 or "Error on saving security configuration" not in str(exc):
                    raise
                time.sleep(0.05 * (2**attempt))
        return self._request("POST", "/api/v1/server", json={"command": command}).json()

    def database_exists(self) -> bool:
        db = require_safe_database(self.database)
        return self._request("GET", f"/api/v1/exists/{quote(db)}").json().get("result") is True

    def ensure_database(self) -> None:
        db = require_safe_database(self.database)
        response = self._request("GET", f"/api/v1/exists/{quote(db)}")
        if response.json().get("result") is True:
            return
        if connect_only(self.settings) and not self._administrator:
            # A connect-only installation creates no database (#68): `cairnmind db create-user` does, once.
            raise ArcadeError(missing_database(self.settings))
        try:
            self.server_command(f"create database {db}")
        except ArcadeError:
            if self._request("GET", f"/api/v1/exists/{quote(db)}").json().get("result") is not True:
                raise

    @contextmanager
    def transaction(self, *, commit: bool = True, commit_timeout: float = REQUEST_TIMEOUT) -> Iterator[ArcadeClient]:
        """A server transaction, committed at the end; with ``commit=False`` it is always rolled back."""
        if self.session_id:
            yield self
            return
        response = self._request("POST", f"/api/v1/begin/{quote(self.database)}",
                                 json={"isolationLevel": "REPEATABLE_READ"})
        session = response.headers.get("arcadedb-session-id")
        if not session:
            raise ArcadeError("ArcadeDB transaction returned no session ID")
        child = ArcadeClient(self.settings, session_id=session, transport=self.transport,
                             _connections=self._connections)
        try:
            yield child
            child._request("POST", f"/api/v1/{'commit' if commit else 'rollback'}/{quote(self.database)}",
                           timeout=commit_timeout if commit else REQUEST_TIMEOUT)
        except BaseException:
            with suppress(ArcadeError, httpx.HTTPError, httpcore.ProtocolError, h11.ProtocolError, OSError):
                child._request("POST", f"/api/v1/rollback/{quote(self.database)}")
            raise
