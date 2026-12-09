"""Shared runtime settings. All persistent state belongs in the WSL filesystem."""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import stat
import sys
import unicodedata
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from cairnmind.pal.file_locks import lock_exclusive, open_lock_file
from cairnmind.pal.path_spelling import canonical_disk_path
from cairnmind.pal.private_files import (
    ensure_private_dir,
    is_link,
    owner_uid_mismatch,
    read_text_shared,
    write_durable_private,
)

# Environment variables are spelled CAIRNMIND_<NAME>. The earlier spelling DEVBRAIN_<NAME> is
# still read, and still set for child processes, so that sessions, project files and shell
# profiles from earlier versions keep working. The new spelling wins when both are present.
ENV_PREFIXES = ("CAIRNMIND_", "DEVBRAIN_")
SESSION_NAMES = ("SESSION_ID", "PACKET_ID", "PROJECT", "CLIENT", "CONTEXT_FILE")
DATA_DIR_NAMES = ("cairnmind", "devbrain")
# What the knowledge service and the interface broker answer on /health. A process started by an
# earlier version answers with the earlier name and is still recognised, so that it can be stopped.
SERVICE_NAMES = ("cairnmind", "devbrain")
BROKER_NAMES = ("cairnmind-cockpit", "devbrain-cockpit")
# The question budget (not extraction, #266) of a new installation on macOS only (elsewhere Settings.ask_timeout): with an MLX
# build on Apple silicon one discovery call took 43 s, so discovery, a repair and the support check need
# about twice the budget of Linux (#231).
DARWIN_ASK_TIMEOUT = 120.0
# Whole-database backups: the suffix written and the envelope format, each with its earlier form.
BACKUP_SUFFIXES = (".cairnmind.json.gz", ".devbrain.json.gz")
BACKUP_FORMATS = ("cairnmind-arcadedb-backup", "devbrain-arcadedb-backup")
# The wait of the MCP handshake probe (doctor --check-mcp, mcp test-connection): a loaded machine needed over 5 s for a
# healthy server's first answer (#611); the bound stops a hang.
MCP_PROBE_TIMEOUT = 15.0
MCP_PROBE_MAX_TIMEOUT = 60.0


def tls_verify(url: str) -> bool:
    """The `verify` of an HTTP client for this address: False only for plain http (#415).

    httpx builds a TLS context with the whole certificate store for every client, about 20 ms, whether or not the
    address is https. A plain http connection has no TLS and nothing to verify, so skipping the store weakens
    nothing; an https address, such as a model server on another computer, is verified as before. Whatever is not
    exactly `http://` (in any case, as httpx reads the scheme) is verified: a space before it, no address, another scheme.
    """
    return not (isinstance(url, str) and url.lower().startswith("http://"))


def env_names(name: str) -> tuple[str, ...]:
    """Both spellings of one variable, the current one first."""
    return tuple(prefix + name for prefix in ENV_PREFIXES)


def derived_database(root: Path, *, raw_root: Path | None = None) -> str:
    """The database name of a data directory that names none: the prefix and a hash of its path.

    A new installation takes `cairnmind_`. A directory that already is an installation keeps the earlier
    `devbrain_` (#369): one with a config.json that names no database (written before the name was saved),
    one that names the earlier derived name, or one whose database files already exist. An unreadable
    config.json counts as existing."""
    canon = canonical_disk_path(root)
    digest = hashlib.sha256(str(canon).encode()).hexdigest()[:16]
    prefix = env_value("ARCADE_DB_PREFIX")
    if prefix is not None:
        return prefix + "_" + digest
    earlier = "devbrain_" + digest
    config = canon / "config.json"
    try:
        stored = json.loads(config.read_text(encoding="utf-8")).get("arcade_database") if config.exists() else "new"
    except (OSError, ValueError, AttributeError):
        stored = ""
    candidates: list[Path] = []
    for cand in (root, raw_root, Path(unicodedata.normalize("NFD", str(canon))) if sys.platform == "darwin" else None):
        if cand is not None and str(cand) != str(canon) and cand not in candidates:
            candidates.append(cand)
    for cand in candidates:
        raw_digest = hashlib.sha256(str(cand).encode()).hexdigest()[:16]
        for legacy_prefix in ("devbrain", "cairnmind"):
            legacy_name = f"{legacy_prefix}_{raw_digest}"
            if stored == legacy_name or (canon / "arcade" / "databases" / legacy_name).exists():
                return legacy_name
    if not stored or stored == earlier or (canon / "arcade" / "databases" / earlier).exists():
        return earlier
    return "cairnmind_" + digest


def is_own_variable(name: str) -> bool:
    return name.startswith(ENV_PREFIXES)


def env_value(name: str, default: str | None = None, environ=None) -> str | None:
    """A configuration variable: the first spelling that is not empty, the current one first. An empty variable (a
    project file can forward one) names nothing, as STABLE_CONTRACT.md says: it never selects another database,
    directory, port or mode."""
    environ = os.environ if environ is None else environ
    for key in env_names(name):
        if environ.get(key):
            return environ[key]
    return default


def session_value(name: str, environ=None, *, strict: bool = True) -> str | None:
    """A variable of the session protocol: the first spelling that is not empty.

    A project file can forward a listed variable as an empty string, so presence proves
    nothing here. Two spellings that are both set and disagree mean that two launchers left
    their marks in one environment: that is refused, or None with ``strict=False``.
    """
    environ = os.environ if environ is None else environ
    values = [environ[key] for key in env_names(name) if environ.get(key)]
    if len(set(values)) > 1:
        if strict:
            current, earlier = env_names(name)
            raise ValueError(f"resume_required: {current} and {earlier} name different sessions")
        return None
    return values[0] if values else None


def set_env(environ, name: str, value: str) -> None:
    """Set both spellings, so that a reader of either version sees the same value."""
    for key in env_names(name):
        environ[key] = value


def drop_env(environ, *names: str) -> None:
    for name in names:
        for key in env_names(name):
            environ.pop(key, None)


def _home_override(environ=None) -> str | None:
    """The data directory named by a variable: the first spelling that is not empty, as in the installer."""
    environ = os.environ if environ is None else environ
    return next((environ[key] for key in env_names("HOME") if environ.get(key)), None)


def env_conflicts(environ=None) -> list[str]:
    """Configuration names whose two spellings are both set and differ; the current spelling is the one used."""
    environ = os.environ if environ is None else environ
    found = []
    for key in environ:
        name = key[len(ENV_PREFIXES[0]):]
        earlier = ENV_PREFIXES[1] + name
        if (not key.startswith(ENV_PREFIXES[0]) or name in SESSION_NAMES or earlier not in environ
                or environ[earlier] == environ[key]):
            continue
        if not (environ[key] and environ[earlier]):
            continue  # an empty spelling counts as unset and is passed over, so nothing is overridden
        found.append(name)
    return sorted(found)


def session_conflicts(environ=None) -> list[str]:
    """Session names whose two spellings name different things; neither is honoured (see session_value)."""
    environ = os.environ if environ is None else environ
    return [name for name in SESSION_NAMES if len({environ[key] for key in env_names(name) if environ.get(key)}) > 1]


def _holds_a_store(path: Path) -> bool:
    """Whether an earlier version left anything there, even a store that lost its configuration file."""
    if is_link(path):
        return True  # also a dangling link: stay on it and fail there, as before
    try:
        return any(path.iterdir())
    except OSError:
        return False


def _default_data_base(environ=None) -> Path:
    """Base directory for the default data directory: %LOCALAPPDATA% on Windows, ~/.local/share on POSIX."""
    if sys.platform == "win32":
        env = os.environ if environ is None else environ
        local = env.get("LOCALAPPDATA")
        if local:
            return Path(local)
        return Path.home() / "AppData" / "Local"
    return Path("~/.local/share").expanduser()


def _resolve_non_planted(raw: Path | str) -> Path:
    from cairnmind.pal.system_links import passes_planted_link
    try:
        expanded = Path(raw).expanduser()
        abs_path = Path(os.path.abspath(expanded))
        if passes_planted_link(abs_path):
            raise ValueError("Directory must belong to the user and be private.")
        return abs_path.resolve(strict=False)
    except ValueError:
        raise
    except (OSError, RuntimeError):
        raise ValueError("Directory must belong to the user and be private.") from None


def _prepare_config_dir(root: Path) -> None:
    from cairnmind.pal.system_links import passes_planted_link
    try:
        expanded = Path(root).expanduser()
        if passes_planted_link(Path(os.path.abspath(expanded))):
            raise ValueError("Directory must belong to the user and be private.")
        if not expanded.exists():
            ensure_private_dir(expanded)
            return
        st = expanded.lstat()
        if (
            not stat.S_ISDIR(st.st_mode)
            or owner_uid_mismatch(expanded) is not None
            or (os.name != "nt" and (stat.S_IMODE(st.st_mode) & 0o002))
        ):
            raise ValueError("Directory must belong to the user and be private.")
    except ValueError:
        raise
    except (OSError, RuntimeError):
        raise ValueError("Directory must belong to the user and be private.") from None


def default_data_dir(environ=None) -> Path:
    """Where this installation keeps its data when no --data-dir is given.

    A directory that an earlier version created is used where it is: it is never moved or
    copied, because project files, running services and the database name all refer to its
    path. Only an installation with no data yet starts under the current name. environ={} gives
    the directory of a plain shell, where no CAIRNMIND_HOME is set.
    """
    chosen = _home_override(environ)
    if chosen:
        return _resolve_non_planted(chosen)
    base = _default_data_base(environ)
    current, earlier = (base / name for name in DATA_DIR_NAMES)
    if _holds_a_store(earlier):
        return _resolve_non_planted(earlier)
    return _resolve_non_planted(current)


def data_dir_note() -> str | None:
    """What a user should know about the directory chosen by default, or None."""
    if _home_override():
        return None
    base = _default_data_base()
    current, earlier = (base / name for name in DATA_DIR_NAMES)
    if _holds_a_store(earlier) and (current / "config.json").is_file():
        return (f"Both {earlier} and {current} hold data; {earlier} is used. "
                f"Choose one explicitly with --data-dir or {ENV_PREFIXES[0]}HOME.")
    return None


# The engine image of `cairnmind engine start --docker` (#272): deploy/arcadedb, published by the release job for
# linux/amd64 and linux/arm64 and pinned by the digest of its index. It must hold arcade_version's ArcadeDB.
ARCADE_IMAGE = "ghcr.io/piotrwozn/cairnmind-arcadedb"
# Published from 6b754ca by the workflow "Database image" (docs/RELEASING.md); "sha256:" and 64 zeros means unpublished.
ARCADE_IMAGE_DIGEST = "sha256:b8f1876a6f68818b974039a33cef2ac9352128b90f3db4dbcc48746b34909df0"


@dataclass
class Settings:
    data_dir: Path
    host: str = "127.0.0.1"
    port: int = 8765
    cockpit_port: int = 8766
    ollama_url: str = "http://127.0.0.1:11434"
    chat_model: str = "hf.co/cairnmind/cairnmind-qwen35-4b-v3-gguf:Q4_K_M"
    embedding_model: str = "qwen3-embedding:0.6b"
    num_ctx: int = 16384
    # The knowledge agent's model server for each role; None is the local Ollama at ollama_url.
    # Checked by memory_models.normalize_memory_model. The model names stay in the two fields above.
    memory_chat: dict | None = None
    memory_embedding: dict | None = None
    # The sensitivity classes (sensitivity.CLASSES) a role on another computer may receive (#181). Checked by
    # memory_egress.allowed_classes: a value that is not a list of distinct known classes sends nothing.
    memory_remote_classes: list = field(default_factory=lambda: ["project"])
    answer_tokens: int = 1200
    max_steps: int = 8
    ask_timeout: float = 60.0
    poll_seconds: float = 10.0
    token: str = ""
    # Storage backend selection (ADR-01): "sqlite" (embedded WAL + FTS5 + vectors) or "arcade" (ArcadeDB server).
    # "" preserves existing ArcadeDB behavior unless state.db or db_path selects SQLite.
    storage_backend: str = ""
    # Optional explicit SQLite database path (ADR-01; e.g. ":memory:" or a custom file path).
    db_path: str = ""
    arcade_url: str = "http://127.0.0.1:2480"
    arcade_user: str = "root"
    arcade_password: str = field(default="", repr=False)
    arcade_database: str = ""
    arcade_version: str = "26.12.1"
    java_executable: str = ""
    # Where the managed engine runs (#272): "native" (Java 21 on this machine) or "docker" (Cairnmind's image).
    # "" until `cairnmind init` chooses: every config.json before 0.13.0 has none, and those engines are native.
    engine_mode: str = ""
    # With engine_mode "docker": run the image built on this machine (`engine start --docker --build`), not the
    # published one. Set only by `engine start --docker`.
    engine_docker_build: bool = False
    # Whether the knowledge agent has models (#274): "enabled", or "disabled" (deterministic-only mode). "" until
    # `cairnmind init` chooses, which counts as enabled; a config.json from before 0.13.0 has none and is enabled.
    knowledge_agent: str = ""
    tmux_executable: str = ""
    # Database access outside this machine (#72): a private file holding the password, and the PEM file of
    # a private certificate authority. Both are absolute paths; see database_credentials.
    arcade_password_file: str = ""
    arcade_ca_file: str = ""
    # Connect-only mode (#68): the address of a database this installation only connects to and never
    # installs, starts or stops. When set it is the address used, in place of arcade_url; see database_mode.
    arcade_connect_url: str = ""
    # Set by load and never saved: where the password came from ("password"), why it cannot be used
    # ("problem"), the values load put in place of the stored ones ("kept": field -> (stored, loaded)) and the
    # variable each of them came from ("environment": field -> spelling).
    _origin: dict = field(default_factory=dict, repr=False, compare=False)
    # Keep every answer of `ask` in the project's answer log (answer_log.py); off unless set to true.
    answer_log: bool = False
    # Configurable structured logging, Prometheus/OTLP metrics, and audit stream (#810); disabled when unset.
    observability: dict | None = None
    # What is kept without end otherwise (#190). At each engine start an engine.log of at least
    # engine_log_bytes is moved to engine.log.1 (older copies shift up, engine_log_copies are kept); a
    # completed job loses its attempt history job_history_days after it last changed (0: never).
    engine_log_bytes: int = 10 * 1024 * 1024
    engine_log_copies: int = 3
    job_history_days: int = 30
    # SCIP multi-language code indexing in the background: never by default. "manual" and "auto" both index
    # in the background only the projects a person turned on with `cairnmind scip enable`; "off" stops those too.
    scip_mode: str = "manual"
    scip_timeout: float = 300.0
    scip_docker_fallback: bool = True
    scip_languages: list = field(default_factory=list)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_initialized", True)

    def __setattr__(self, name: str, value: object) -> None:
        object.__setattr__(self, name, value)
        if self.__dict__.get("_initialized") and not name.startswith("_"):
            origin = self.__dict__.get("_origin")
            if isinstance(origin, dict):
                kept = origin.get("kept")
                if isinstance(kept, dict) and name in kept:
                    new_origin = {**origin, "kept": {k: v for k, v in kept.items() if k != name}}
                    env_map = origin.get("environment")
                    if isinstance(env_map, dict) and name in env_map:
                        new_origin["environment"] = {k: v for k, v in env_map.items() if k != name}
                    object.__setattr__(self, "_origin", new_origin)

    @property
    def url(self) -> str:
        host = self.host.strip()
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.port}"

    @classmethod
    def load(
        cls,
        data_dir: Path | None = None,
        *,
        create: bool = False,
        backend: str | None = None,
        db_path: str | None = None,
    ) -> Settings:
        """Read settings without filesystem writes unless initialization is explicit."""
        raw_root = _resolve_non_planted(data_dir if data_dir is not None else default_data_dir())
        root = canonical_disk_path(raw_root)
        path = root / "config.json"
        if create:
            _prepare_config_dir(root)
            root = canonical_disk_path(root)
            with open_lock_file(root / "config.lock") as lock:
                lock_exclusive(lock)
                obj = cls.load(data_dir, create=False)
                changed = False
                if not obj.token:
                    obj.token = secrets.token_urlsafe(32)
                    changed = True
                # Only the managed engine on this machine gets a generated password, kept in config.json
                # as before (#72). The password of a database this installation only connects to (#68) is
                # set where that server runs, and comes from the environment or a file.
                from cairnmind.storage.database_mode import connect_only_configured, savable
                effective = replace(
                    obj,
                    storage_backend=backend or obj.storage_backend,
                    db_path=db_path.strip() if db_path is not None else obj.db_path,
                )
                active_backend = resolved_backend(effective)
                # The connect address is saved the first time it is seen in the environment (#68): a command
                # started later without the variable (another shell, a terminal server started before the
                # export) must not find a managed installation here and start an engine with an empty store.
                # Only when config.json names none: a different address in the variable is used by that
                # process, as for every other variable, and config.json keeps what it has.
                seen = obj._origin["kept"].get("arcade_connect_url")
                if (active_backend == "arcade" and seen and not seen[0]
                        and obj.arcade_connect_url == seen[1] and savable(seen[1])
                        and not obj._origin.get("connect_problem")):
                    del obj._origin["kept"]["arcade_connect_url"]
                    obj._origin["environment"].pop("arcade_connect_url", None)  # config.json holds it from now on
                    obj._origin["connect_saved"] = True
                    changed = True
                if obj._origin.get("password") == "none" and not connect_only_configured(effective):
                    obj.arcade_password = secrets.token_urlsafe(32)
                    obj._origin["password"] = "config"  # noqa: S105 - origin label, not a secret
                    obj._origin["kept"].pop("arcade_password", None)
                    changed = True
                if changed:
                    obj.save()
                if backend:
                    obj.storage_backend = backend
                if db_path is not None:
                    obj.db_path = db_path.strip()
                return obj
        values = json.loads(read_text_shared(path)) if path.exists() else {}
        values.pop("data_dir", None)
        values = {k: v for k, v in values.items() if k in cls.__dataclass_fields__ and not k.startswith("_")}
        if path.exists():
            values.setdefault("knowledge_agent", "enabled")  # written before 0.13.0: its models count as configured
        if sys.platform == "darwin":  # only where config.json names none: a stored budget is the user's
            values.setdefault("ask_timeout", DARWIN_ASK_TIMEOUT)
        for timeout_field in ("ask_timeout", "scip_timeout"):
            raw_timeout = values.get(timeout_field)
            if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool) and not math.isfinite(float(raw_timeout)):
                values.pop(timeout_field, None)
        stored = dict(values)
        kept = {}
        environment = {}  # field -> the spelling of the variable that supplied it (topology.py names it)
        for name, variable in (("storage_backend", "BACKEND"),
                               ("storage_backend", "STORAGE_BACKEND"),
                               ("db_path", "DB_PATH"),
                               ("arcade_url", "ARCADE_URL"),
                               ("arcade_user", "ARCADE_USER"),
                               ("arcade_database", "ARCADE_DATABASE"),
                               ("arcade_password_file", "ARCADE_PASSWORD_FILE"),
                               ("arcade_ca_file", "ARCADE_CA_FILE"),
                               ("arcade_connect_url", "ARCADE_CONNECT_URL"),
                               ("java_executable", "JAVA_EXECUTABLE"),
                               ("tmux_executable", "TMUX_EXECUTABLE"),
                               ("port", "PORT"),
                               ("cockpit_port", "COCKPIT_PORT"),
                               ("ollama_url", "OLLAMA_URL"),
                               ("scip_mode", "SCIP_MODE"),
                               ("scip_timeout", "SCIP_TIMEOUT"),
                               ("scip_docker_fallback", "SCIP_DOCKER_FALLBACK")):
            # an empty variable names nothing (env_value); for the connect address it must not turn a connect-only
            # installation into a managed one
            spelling = next((key for key in env_names(variable) if os.environ.get(key)), None)
            override = os.environ[spelling] if spelling else None
            if override is None:
                continue
            if name in ("port", "cockpit_port"):
                try:
                    override = int(override)
                    if not 0 < override < 65536:
                        raise ValueError
                except ValueError:
                    raise ValueError(f"{spelling} must be a port number from 1 to 65535.") from None
            elif name == "scip_mode":
                override = override.strip().lower()
                if override not in {"auto", "manual", "off"}:
                    raise ValueError(f"{spelling} must be one of: auto, manual, off.")
            elif name == "scip_timeout":
                try:
                    override = float(override)
                    if not math.isfinite(override) or override <= 0:
                        raise ValueError
                except ValueError:
                    raise ValueError(f"{spelling} must be a positive number of seconds.") from None
            elif name == "scip_docker_fallback":
                lowered = override.strip().lower()
                if lowered in {"1", "true", "yes", "on"}:
                    override = True
                elif lowered in {"0", "false", "no", "off"}:
                    override = False
                else:
                    raise ValueError(f"{spelling} must be true or false.")
            values[name] = override
            kept[name] = (stored.get(name), override)
            if override != stored.get(name):  # a variable that repeats config.json supplies nothing
                environment[name] = spelling
        # Connect-only (#68): arcade_connect_url is the address. The stored arcade_url stays as it is in
        # config.json, so that removing the setting brings the managed engine back.
        from cairnmind.storage import connect_messages
        from cairnmind.storage.said import Said
        connect, conflict = values.get("arcade_connect_url") or "", None
        if connect and not isinstance(connect, str):
            conflict = Said(connect_messages.CONNECT_NOT_AN_ADDRESS)
            values["arcade_connect_url"] = ""
        elif connect:
            named = env_value("ARCADE_URL")
            if named and named.rstrip("/") != connect.rstrip("/"):
                conflict = Said(connect_messages.CONNECT_AND_URL_DIFFER)
            kept["arcade_url"] = (stored.get("arcade_url"), connect)
            values["arcade_url"] = connect
        # The password: the environment, then arcade_password_file, then config.json for this machine only.
        from cairnmind.storage.database_credentials import resolve_password
        password, source, problem = resolve_password(values)
        problem = conflict or problem
        if password != stored.get("arcade_password", ""):
            kept["arcade_password"] = (stored.get("arcade_password"), password)
        values["arcade_password"] = password
        # An existing installation keeps its name (derived_database, #369).
        prefix = env_value("ARCADE_DB_PREFIX", "cairnmind")
        derived = derived_database(root, raw_root=raw_root)
        if not values.get("arcade_database"):
            if not prefix or not prefix.replace("_", "").isalnum():
                raise ValueError("Invalid ArcadeDB database prefix")
            values["arcade_database"] = derived
        # The first save stores the derived name in config.json, so it is recognised by its value.
        named_database = "derived" if values["arcade_database"] == derived else "configured"
        # The same holds for the user: the first save writes the default root, so root read back from
        # config.json counts as the default; only the environment sets it on purpose.
        named_user = "configured" if "arcade_user" in kept or values.get("arcade_user", "root") != "root" else "default"
        obj = cls(data_dir=root, **values, _origin={"password": source, "problem": problem, "kept": kept,
                                                    "environment": environment, "database": named_database, "connect_problem": conflict,
                                                    "user": named_user, "raw_data_dir": raw_root})
        if backend:
            obj.storage_backend = backend
        if db_path is not None:
            obj.db_path = db_path.strip()
        return obj

    def save(self) -> None:
        _prepare_config_dir(self.data_dir)
        values = asdict(self)
        values.pop("_origin", None)
        values["data_dir"] = str(self.data_dir)
        # A value load took from the environment or a password file stays out of config.json while it is
        # unchanged: config.json keeps what it had (#72). A value changed since load is saved.
        for name, (stored, loaded) in (self._origin or {}).get("kept", {}).items():
            if values.get(name) == loaded:
                if stored is None:
                    values.pop(name, None)
                else:
                    values[name] = stored
        path = self.data_dir / "config.json"
        # Atomic, owner-readable configuration, including the local bearer token.
        write_durable_private(path, json.dumps(values, indent=2), prefix=".config-")


def resolved_backend(settings: Settings) -> str:
    """Resolve active storage backend ('sqlite' or 'arcade') per ADR-01."""
    chosen = (getattr(settings, "storage_backend", "") or "").strip().lower()
    if chosen in {"sqlite", "arcade"}:
        return chosen
    if chosen:
        raise ValueError(f"Unsupported storage_backend: {chosen!r} (expected 'sqlite' or 'arcade').")
    if getattr(settings, "db_path", ""):
        return "sqlite"
    from cairnmind.storage.database_mode import connect_only_configured

    raw_dir = getattr(settings, "data_dir", None)
    if not raw_dir:
        return "arcade"
    data_dir = Path(raw_dir)
    mig_path = data_dir / "runtime" / "migration-state.json"
    with suppress(OSError, ValueError):
        if mig_path.is_file():
            mig = json.loads(mig_path.read_text(encoding="utf-8"))
            if isinstance(mig, dict) and mig.get("cutover_done") is not True:
                direction = mig.get("direction")
                if direction == "sqlite_to_arcade":
                    return "sqlite"
                if direction == "arcade_to_sqlite":
                    return "arcade"
    if connect_only_configured(settings):
        return "arcade"
    arcade_dbs = data_dir / "arcade" / "databases"
    has_arcade_db = False
    with suppress(OSError):
        has_arcade_db = arcade_dbs.is_dir() and any(arcade_dbs.iterdir())
    has_state_db = False
    with suppress(OSError):
        has_state_db = (data_dir / "state.db").is_file()
    if has_state_db and not has_arcade_db:
        return "sqlite"
    return "arcade"


def sqlite_db_path(settings: Settings) -> Path | str:
    """Resolve the SQLite database path (``data_dir/state.db`` or ``db_path`` override, ADR-01)."""
    override = (getattr(settings, "db_path", "") or "").strip()
    if override == ":memory:":
        return ":memory:"
    if override:
        return _resolve_non_planted(override)
    return _resolve_non_planted(settings.data_dir) / "state.db"

