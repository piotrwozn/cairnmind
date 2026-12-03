"""Whether this installation manages its own ArcadeDB engine or only connects to one (#68).

Managed: the address is plain http on this machine and nothing says otherwise. Cairnmind installs the
pinned engine into the data directory, starts it when a command needs it and stops it on request.

Connect-only: the database runs somewhere this installation does not control, a container, a server
or a cluster. The installation never installs, starts or stops an engine and never creates a
database; it signs in, checks the server's version and uses the database it was given. That mode is
in force when

- ``arcade_connect_url`` (the variable CAIRNMIND_ARCADE_CONNECT_URL) names the address, on any host,
  this machine included (a container on 127.0.0.1); or
- ``arcade_url`` names an address the managed engine could never serve: another host, or https.

``arcade_connect_url`` replaces ``arcade_url`` as the address (Settings.load), so every rule of #72
applies to it unchanged: https with verification, a dedicated user and a password from outside
config.json for a host other than this machine. A loopback ``arcade_url`` without
``arcade_connect_url`` stays managed, as in every earlier release.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from cairnmind.storage import connect_messages, credential_messages, schema_messages
from cairnmind.storage.said import Said

LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
CONNECT_SETTING = "arcade_connect_url"
DEPLOYMENT_GUIDE = "docs/DEPLOYMENT.md"


def is_managed_url(url: str) -> bool:
    """Whether ``url`` is one the managed engine can serve: plain http on this machine (#72)."""
    try:
        parsed = urlparse(url)
        return parsed.scheme == "http" and parsed.hostname in LOOPBACK
    except (ValueError, TypeError, AttributeError):
        return False


def connect_only_configured(settings) -> bool:
    """Whether settings name a connect-only ArcadeDB target regardless of active storage_backend."""
    return bool(getattr(settings, CONNECT_SETTING, "")) or not is_managed_url(settings.arcade_url)


def connect_only(settings) -> bool:
    if not connect_only_configured(settings):
        return False
    from cairnmind.config import resolved_backend
    return resolved_backend(settings) != "sqlite"


def clear_connect_only_fields(settings) -> None:
    """Clear connect-only ArcadeDB fields when an installation switches to embedded SQLite."""
    from cairnmind.config import Settings, derived_database
    origin = getattr(settings, "_origin", None)
    raw_kept = origin.get("kept") if isinstance(origin, dict) else None
    orig_kept: dict[str, Any] = raw_kept if isinstance(raw_kept, dict) else {}
    stored_connect = (orig_kept.get("arcade_connect_url") or (None,))[0]
    stored_url = (orig_kept.get("arcade_url") or (None,))[0]
    url_was_remote = (
        not is_managed_url(getattr(settings, "arcade_url", ""))
        or (isinstance(stored_url, str) and bool(stored_url) and not is_managed_url(stored_url))
    )
    had_connect = connect_only_configured(settings) or bool(stored_connect) or url_was_remote
    cleared_keys = ["arcade_connect_url", "arcade_password_file", "arcade_ca_file"]
    settings.arcade_connect_url = ""
    settings.arcade_password_file = ""
    settings.arcade_ca_file = ""
    if url_was_remote:
        settings.arcade_url = str(Settings.__dataclass_fields__["arcade_url"].default)
        cleared_keys.append("arcade_url")
    if had_connect:
        settings.arcade_user = "root"
        settings.arcade_database = derived_database(settings.data_dir)
        cleared_keys.extend(["arcade_user", "arcade_database"])
    cur_origin = getattr(settings, "_origin", None)
    cur_kept = cur_origin.get("kept") if isinstance(cur_origin, dict) and isinstance(cur_origin.get("kept"), dict) else None
    if cur_kept is not None:
        for key in cleared_keys:
            cur_kept.pop(key, None)


def storage_summary(settings) -> dict[str, Any]:
    """Summary of the active storage target for status and disk-size reports."""
    from cairnmind.config import resolved_backend, sqlite_db_path
    if resolved_backend(settings) == "sqlite":
        path = str(sqlite_db_path(settings))
        return {"mode": "sqlite", "backend": "sqlite", "engine": "sqlite", "path": path, "url": path, "on_this_machine": True}
    return {**describe(settings), "url": address(settings)}


def mode(settings) -> str:
    return "connect" if connect_only(settings) else "managed"


def host(settings) -> str:
    try:
        return urlparse(settings.arcade_url).hostname or "unknown"
    except (ValueError, TypeError, AttributeError):
        return "unknown"


def on_this_machine(settings) -> bool:
    return host(settings) in LOOPBACK


def address(settings) -> str:
    """The database address as a message or a report may show it: never with a user, a password, a query
    or a fragment. ArcadeClient refuses such an address and sends nothing, but what a person typed there
    by mistake must not come back in `doctor`, `engine status` or a refusal that gets pasted elsewhere."""
    return shown(settings.arcade_url)


def shown(url: Any) -> str:
    """Any address (the database's, a model server's) as a message may show it: see address."""
    if isinstance(url, str) and not any(mark in url for mark in "@?#"):
        return url
    parsed_path = ""
    try:
        parsed = urlparse(url)
        name, port, scheme = parsed.hostname, parsed.port, parsed.scheme
        parsed_path = parsed.path.rstrip("/")
    except (ValueError, TypeError, AttributeError):
        name = port = scheme = None
    if not name or scheme not in ("http", "https"):
        return Said(connect_messages.ADDRESS_NOT_VALID)
    name = f"[{name}]" if ":" in name else name
    return f"{scheme}://{name}" + (f":{port}" if port else "") + parsed_path


def savable(url) -> bool:
    """Whether ``url`` may be written to config.json as the connect address: an address and nothing else."""
    try:
        parsed = urlparse(url)
        return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
                and not any(mark in url for mark in "@?#"))
    except (ValueError, TypeError, AttributeError):
        return False


def saved_note(settings) -> Said:
    """Said once, when the address from the variable is written to config.json (Settings.load). It is only printed,
    never written to a file: the person's language is chosen where it is shown."""
    return Said(connect_messages.SAVED_NOTE, address=address(settings), path=settings.data_dir / "config.json")


def why(settings) -> Said:
    """One sentence: what puts this installation in connect-only mode."""
    if getattr(settings, CONNECT_SETTING, ""):
        return Said(connect_messages.WHY_SETTING)
    return Said(connect_messages.WHY_REMOTE if not on_this_machine(settings) else connect_messages.WHY_HTTPS)


def refusal(settings, action: str) -> Said:
    """Why an engine command does nothing here, for ``action``: one of connect_messages.ACTION_*."""
    return Said(connect_messages.REFUSAL, address=address(settings), why=why(settings), action=Said(action),
                guide=DEPLOYMENT_GUIDE)


def supported_versions(settings) -> tuple[str, ...]:
    """The ArcadeDB releases this release of Cairnmind works with: the one it pins."""
    return (settings.arcade_version,)


def server_version(info) -> str:
    return str((info or {}).get("version", "")).split(" ", 1)[0]


def version_problem(settings, info) -> str | None:
    """Why the server that answered with ``info`` must not be used, or None."""
    actual, supported = server_version(info), supported_versions(settings)
    if actual in supported:
        return None
    if not connect_only(settings):
        return Said(schema_messages.ARCADE_RELEASE_PINNED, pinned=settings.arcade_version)
    return Said(schema_messages.ARCADE_RELEASE_UNSUPPORTED, address=address(settings), actual=actual or "unknown",
                supported=", ".join(supported), guide=DEPLOYMENT_GUIDE)


def unavailable(settings, detail: str | None = None) -> Said:
    """The server did not answer, in connect-only mode: say where it was looked for and that nothing starts here."""
    return Said(connect_messages.UNAVAILABLE, address=address(settings), why=why(settings),
                reason=f" ({detail})" if detail else "")


def missing_database(settings) -> Said:
    """The database does not exist, in connect-only mode, where none is ever created by an ordinary command."""
    derived = "" if (getattr(settings, "_origin", None) or {}).get("database") != "derived" else Said(
        credential_messages.MISSING_DERIVED)
    # ArcadeDB answers {"result": false} to a user without rights on a database that exists, as to one that
    # does not exist (measured on 26.11.1, #242): both causes are named, or create-user is suggested in a loop.
    user = settings.arcade_user
    rights = "" if user == "root" else Said(credential_messages.MISSING_RIGHTS, user=user)
    whose = "" if user == "root" else Said(credential_messages.MISSING_WHOSE, user=user)
    return Said(credential_messages.MISSING_DATABASE, database=settings.arcade_database, address=address(settings),
                whose=whose, derived=derived, rights=rights)


def sign_in_refused(settings) -> Said:
    """What to add when the server does not accept the user of a connect-only installation."""
    # The 30 seconds were measured on 26.11.1 (#242): accepted again 31 s after seven wrong passwords.
    return Said(credential_messages.SIGN_IN_REFUSED, address=address(settings), user=settings.arcade_user)


ENGINE_MODES = ("native", "docker")
MODE_INVALID = "engine_mode in config.json is {value}; it must be native or docker."


def engine_mode(settings) -> str:
    """'native' or 'docker' for a managed installation (#272). Empty, as every config.json before 0.13.0 has it,
    is native: those installations run the native engine. Any other value is refused, never guessed."""
    value = getattr(settings, "engine_mode", "")
    if value == "":
        return "native"
    if value in ENGINE_MODES:
        return value
    raise ValueError(Said(MODE_INVALID, value=repr(value)[:80]))  # its Polish form is in engine_docker.MESSAGES


def describe(settings) -> dict:
    """What `engine status`, `status` and `doctor` say about where storage runs."""
    result = {"mode": mode(settings), "host": host(settings)}
    if result["mode"] == "connect":
        result["reason"] = why(settings)
        result["engine"] = "not managed by this installation: never installed, started or stopped here"
    else:
        try:
            result["engine"] = engine_mode(settings)
        except ValueError as exc:
            result["engine"], result["engine_problem"] = "unknown", Said.of(exc)
    return result
