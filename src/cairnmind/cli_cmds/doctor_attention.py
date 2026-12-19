"""What `cairnmind doctor` says in a terminal, and what the installer prints of it (#244, #287).

Run as ``cairnmind doctor | python -I -m cairnmind.cli_cmds.doctor_attention``. It reads the doctor report as JSON on
standard input and prints the summary: where memory is kept, what is required and present, what is required and
missing, what is optional, and the next step. The installer prints the same summary as `cairnmind doctor` in a
terminal; the full report is `cairnmind doctor --json`. The exit code of `cairnmind doctor` is 1 exactly when
required_missing is not empty (#313). An installation that only reads a store another one writes is not missing
anything (#373): the summary says so and who writes.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from contextlib import suppress
from pathlib import Path

from cairnmind.cli_cmds.first_start import (
    CLIENT_NAMES,
    CLIENT_OFF,
    CLIENT_ON,
    DATA_DIR,
    ENGINE_DOWN,
    ENGINE_NOT_INSTALLED,
    ENGINE_ON_DEMAND,
    ENGINE_READY,
    ENGINE_RELEASE,
    FULL_REPORT,
    INIT_MARKED,
    JAVA_NEEDED,
    KNOWLEDGE_DISABLED,
    MODELS_OFF,
    MODELS_ON,
    NEXT_FIX,
    NEXT_PROJECTS,
    NEXT_START,
    NOTES,
    NOTHING_MISSING,
    OPTIONAL_BROKEN,
    OPTIONAL_OFF,
    OPTIONAL_ON,
    READER_ROLE,
    REPORT_UNREADABLE,
    REQUIRED_MISSING,
    REQUIRED_PRESENT,
    SERVER_DOWN_CONNECT,
    SERVICE_ON_DEMAND,
    SERVICE_RUNNING,
    THIS_MAC,
    WORKSPACE_OFF,
    WORKSPACE_ON,
    cockpit_status,
)
from cairnmind.pal import platform_hints
from cairnmind.pal.process_control import quote_arg
from cairnmind.pal.terminal_safe import safe_text
from cairnmind.storage.engine_docker import DOCKER_ATTENTION
from cairnmind.storage.graph_duplicates import IN_PROJECT, IN_REMOVED_PROJECT

# Keys every doctor report has; an object without all of them (`cairnmind init` prints one with data_dir alone)
# is not a report that found nothing.
REPORT_KEYS = frozenset({"environment_notes", "data_dir", "store_writer"})

VALUE_NOT_FOUND = "not found"
VALUE_UNKNOWN = "unknown"
VALUE_ITS_ADDRESS = "its address"
VALUE_ITS_DATA_DIR = "its data directory"
VALUE_NO_ANSWER = "no answer"
VALUE_RELEASE = "release"
VALUE_INTEGRITY_FAILED = "integrity check failed"
VALUE_UNKNOWN_ERROR = "unknown error"
VALUE_NONE = "none"

JAVA_NO_ANSWER = "Java did not answer: {error}"
CONTAINER_UNIDENTIFIED = "The engine container cannot be identified"
DB_SERVER_UNUSABLE = "The database server cannot be used: {error}"
DB_UNREADABLE = "The memory database cannot be read; see cairnmind doctor --json."
STORE_WRITER_READER = "Store writer: reader. {detail} {next_step}"
STORE_WRITER_LOST = "Store writer: lost. {detail} {next_step}"
STORE_WRITER_UNKNOWN = "Store writer: unknown. {detail} {next_step}"
STORE_WRITER_OTHER = "Store writer: {role}. {detail} {next_step}"
PULSE_BROKEN = "Memory Pulse: BROKEN ({reasons})"
MCP_HANDSHAKE_FAILED = "MCP Handshake failed: {error}"
OLLAMA_DOWN = "Ollama does not answer; local models need `ollama serve`."
CHAT_MODEL_NOT_DOWNLOADED = "The chat model is not downloaded; run cairnmind models pull."
EMBEDDING_MODEL_NOT_DOWNLOADED = "The embedding model is not downloaded; run cairnmind models pull."
MODEL_NOT_DOWNLOADED = "The {role} model is not downloaded; run cairnmind models pull."
CHAT_SERVER_DOWN = "The chat model server at {url} does not answer."
EMBEDDING_SERVER_DOWN = "The embedding model server at {url} does not answer."
MODEL_SERVER_DOWN = "The {role} model server at {url} does not answer."
CLIENT_CONTRACT_FAILED = "{client} is installed but its contract checks fail; see cairnmind doctor --contract."
SQLITE_DATABASE = "Embedded SQLite database ({path})"
PREFLIGHT_HEADING = "Pre-flight:"
PULSE_SUMMARY = "Memory Pulse: {status} ({drift} drift, {stale} stale tests, {degraded} degraded)"
MCP_CLIENTS_SUMMARY = "MCP Clients: {clients}"
MCP_HANDSHAKE_OK = "MCP Handshake: OK ({latency} ms, {stdio})"
MCP_HANDSHAKE_FAILED_PREFLIGHT = "MCP Handshake: FAILED ({error})"
STDIO_CLEAN = "stdio clean"
STDIO_DIRTY = "stdio dirty"
SECURITY_GUARDS_SUMMARY = "Security Guards: Read-before-write ACK {ack}, snapshot profile={profile}"

MESSAGES = {
    VALUE_NOT_FOUND: "nie znaleziono",
    VALUE_UNKNOWN: "nieznany",
    VALUE_ITS_ADDRESS: "jego adres",
    VALUE_ITS_DATA_DIR: "jego katalog danych",
    VALUE_NO_ANSWER: "brak odpowiedzi",
    VALUE_RELEASE: "wydanie",
    VALUE_INTEGRITY_FAILED: "test integralności nie powiódł się",
    VALUE_UNKNOWN_ERROR: "nieznany błąd",
    VALUE_NONE: "brak",
    JAVA_NO_ANSWER: "Java nie odpowiedziała: {error}",
    CONTAINER_UNIDENTIFIED: "Nie można zidentyfikować kontenera silnika",
    DB_SERVER_UNUSABLE: "Nie można użyć serwera bazy danych: {error}",
    DB_UNREADABLE: "Nie można odczytać bazy pamięci; zobacz cairnmind doctor --json.",
    STORE_WRITER_READER: "Zapis do bazy: tylko odczyt. {detail} {next_step}",
    STORE_WRITER_LOST: "Zapis do bazy: rola utracona. {detail} {next_step}",
    STORE_WRITER_UNKNOWN: "Zapis do bazy: rola nieznana. {detail} {next_step}",
    STORE_WRITER_OTHER: "Zapis do bazy: {role}. {detail} {next_step}",
    PULSE_BROKEN: "Memory Pulse: USZKODZONY ({reasons})",
    MCP_HANDSHAKE_FAILED: "Uzgodnienie MCP nie powiodło się: {error}",
    OLLAMA_DOWN: "Ollama nie odpowiada; lokalne modele wymagają `ollama serve`.",
    CHAT_MODEL_NOT_DOWNLOADED: "Model czatu nie został pobrany; uruchom cairnmind models pull.",
    EMBEDDING_MODEL_NOT_DOWNLOADED: "Model embeddingu nie został pobrany; uruchom cairnmind models pull.",
    MODEL_NOT_DOWNLOADED: "Model ({role}) nie został pobrany; uruchom cairnmind models pull.",
    CHAT_SERVER_DOWN: "Serwer modelu czatu pod adresem {url} nie odpowiada.",
    EMBEDDING_SERVER_DOWN: "Serwer modelu embeddingu pod adresem {url} nie odpowiada.",
    MODEL_SERVER_DOWN: "Serwer modelu ({role}) pod adresem {url} nie odpowiada.",
    CLIENT_CONTRACT_FAILED: "{client} jest zainstalowany, ale testy jego kontraktu nie przechodzą; zobacz cairnmind doctor --contract.",
    SQLITE_DATABASE: "Wbudowana baza SQLite ({path})",
    PREFLIGHT_HEADING: "Kontrole wstępne:",
    PULSE_SUMMARY: "Memory Pulse: {status} ({drift} rozbieżności, {stale} nieaktualnych testów, {degraded} zdegradowanych)",
    MCP_CLIENTS_SUMMARY: "Klienci MCP: {clients}",
    MCP_HANDSHAKE_OK: "Uzgodnienie MCP: OK ({latency} ms, {stdio})",
    MCP_HANDSHAKE_FAILED_PREFLIGHT: "Uzgodnienie MCP: BŁĄD ({error})",
    STDIO_CLEAN: "czyste stdio",
    STDIO_DIRTY: "zanieczyszczone stdio",
    SECURITY_GUARDS_SUMMARY: "Ochrona bezpieczeństwa: ACK odczytu przed zapisem {ack}, profil migawki={profile}",
}

_ROLE_DOWNLOAD_TEMPLATES = {
    "chat": CHAT_MODEL_NOT_DOWNLOADED,
    "embedding": EMBEDDING_MODEL_NOT_DOWNLOADED,
}
_ROLE_SERVER_TEMPLATES = {
    "chat": CHAT_SERVER_DOWN,
    "embedding": EMBEDDING_SERVER_DOWN,
}
_STORE_WRITER_TEMPLATES = {
    "reader": STORE_WRITER_READER,
    "lost": STORE_WRITER_LOST,
    "unknown": STORE_WRITER_UNKNOWN,
}


def _t(text: str, language: str, **values) -> str:
    # terminal_i18n merges MESSAGES of this module: import lazily to avoid a circular import.
    if language == "en":
        return text.format(**values) if values else text
    from cairnmind.terminal.terminal_i18n import tr
    return tr(text, language, **values)


def _say_value(value: object, language: str) -> str:
    if language == "en":
        return str(value)
    from cairnmind.storage.said import Said
    from cairnmind.terminal.terminal_i18n import CATALOG, LEGACY, tr, tr_said
    if isinstance(value, Said):
        return tr_said(value, language)
    text = str(value)
    if text in CATALOG or text in LEGACY:
        return tr(text, language)
    return text


def _line(text: object, limit: int = 300) -> str:
    return safe_text(" ".join(str(text).split()), limit=limit)


def _address(url: object) -> str:
    return str(url or "").strip().rstrip("/").lower()


def _prerequisites(report: dict, language: str = "en") -> list[str]:
    """Java, Docker or the engine's mode that stop an engine from starting; a line for each."""
    lines = []
    java = report.get("java") or {}
    if java and java.get("needed") is not False:
        if java.get("compatible") is False or not (java.get("executable") or java.get("on_path")):
            found = java.get("error") or java.get("version") or _t(VALUE_NOT_FOUND, language)
            hint = _t(platform_hints.hint("java"), language)
            lines.append(_line(_t(JAVA_NEEDED, language, found=_say_value(found, language), hint=hint)))
        elif java.get("error"):
            # A -version that timed out or failed: Java is there, it did not answer, as after a first install.
            lines.append(_line(_t(JAVA_NO_ANSWER, language, error=java["error"])))
    docker = report.get("docker") or {}
    if docker.get("available") is False:
        raw_error = docker.get("error")
        error = _say_value(raw_error, language) if raw_error else _t(VALUE_UNKNOWN, language)
        lines.append(_line(_t(DOCKER_ATTENTION, language, error=error)))
    elif (docker.get("container") or {}).get("state") in ("not ours", "unknown"):
        raw_container_err = docker["container"].get("error")
        lines.append(_line(_say_value(raw_container_err, language) if raw_container_err
                           else _t(CONTAINER_UNIDENTIFIED, language)))
    arcade = report.get("arcadedb") or {}
    if arcade.get("engine_problem"):
        lines.append(_line(_say_value(arcade["engine_problem"], language)))
    return lines


def _on_demand(report: dict) -> bool:
    """A managed engine that is installed, can start and is simply not running: the next command that needs it
    starts it, as it does the service. Not a fault."""
    arcade = report.get("arcadedb") or {}
    return (arcade.get("mode") != "connect" and arcade.get("available") is False and arcade.get("installed") is not False
            and _cause(arcade.get("error")) == "ConnectError" and not _prerequisites(report))


def _cause(error: object) -> str:
    """The name in the parentheses of 'Local ArcadeDB is unavailable (ConnectError); ...'; the text when there is none."""
    text = str(error or "")
    return text.partition("(")[2].partition(")")[0] or text


def _copy_of_the_writer(writer: dict) -> bool:
    """A reader whose identity was made from the writer's own: its data directory was moved or copied (store_writer)."""
    return bool(writer.get("copied_from")) and writer.get("copied_from") == (writer.get("writer") or {}).get("installation")


def required_missing(report: dict, language: str = "en") -> list[str]:
    """One plain line per required part of the report that is missing or unusable; cairnmind doctor exits 1 for these."""
    lines = _prerequisites(report, language)
    arcade = report.get("arcadedb") or {}
    sqlite_mode = report.get("storage_backend") == "sqlite" or arcade.get("needed") is False
    if sqlite_mode:
        pass
    elif arcade.get("sign_in_refused"):  # another data directory's engine answers here: the text names the way out
        lines.append(_line(_say_value(arcade.get("error") or "", language), limit=900))
    elif arcade.get("available") is False:
        if arcade.get("mode") == "connect":
            raw_err = arcade.get("error") or arcade.get("reason")
            error = _say_value(raw_err, language) if raw_err else _t(VALUE_NO_ANSWER, language)
            lines.append(_line(_t(SERVER_DOWN_CONNECT, language, url=arcade.get("url") or _t(VALUE_ITS_ADDRESS, language),
                                  error=error)))
        elif arcade.get("installed") is False:
            lines.append(_line(_t(ENGINE_NOT_INSTALLED, language)))
        elif not lines and not _on_demand(report):  # Java, Docker or the mode above already names what stops it
            raw_err = arcade.get("error") or arcade.get("reason")
            cause = _cause(raw_err) if raw_err else _t(VALUE_NO_ANSWER, language)
            lines.append(_line(_t(ENGINE_DOWN, language, url=arcade.get("url") or _t(VALUE_ITS_ADDRESS, language),
                                  error=cause)))
    elif arcade.get("error"):
        lines.append(_line(_t(DB_SERVER_UNUSABLE, language, error=_say_value(arcade["error"], language))))
    elif arcade.get("version_matches") is False:
        lines.append(_line(_t(ENGINE_RELEASE, language, url=arcade.get("url") or _t(VALUE_ITS_ADDRESS, language),
                              found=arcade.get("version") or _t(VALUE_UNKNOWN, language),
                              pinned=arcade.get("configured_version") or _t(VALUE_RELEASE, language))))
    elif arcade.get("database_available") is False:
        lines.append(_line(_t(DB_UNREADABLE, language)))
    knowledge = report.get("knowledge_agent")
    if knowledge and knowledge != KNOWLEDGE_DISABLED:
        lines.append(_line(_say_value(knowledge, language)))  # a stored value that is neither enabled nor disabled
    writer = report.get("store_writer") or {}
    # "unknown" because the engine did not answer is the engine's state, already said above or present on demand.
    unknown_for_the_engine = writer.get("role") == "unknown" and (
        arcade.get("available") is False or (sqlite_mode and not (report.get("sqlite") or {}).get("exists"))
    )
    # A reader is how a second installation is meant to be (#373); a lost role, an unknown one, a mixed store and a
    # copy of the writer's own data directory (it cannot write and nobody meant it) are not.
    if ((writer.get("role") in {"lost", "unknown"} or writer.get("problem") or _copy_of_the_writer(writer))
            and not unknown_for_the_engine):
        role = writer.get("role")
        detail = _say_value(writer.get("problem") or writer.get("reason") or "", language)
        next_step = writer.get("next") or ""
        template = _STORE_WRITER_TEMPLATES.get(role) if isinstance(role, str) else None
        if template:
            lines.append(_line(_t(template, language, detail=detail, next_step=next_step)))
        else:
            lines.append(_line(_t(STORE_WRITER_OTHER, language, role=role, detail=detail, next_step=next_step)))
    # Commands here are refused; whole, so the command that ends a refusal is never cut off (#319).
    lines += [_line(_say_value(note, language), limit=600) for note in report.get("environment_blockers") or []]
    pulse = report.get("pulse")
    if isinstance(pulse, dict) and pulse.get("status") == "broken":
        reasons = pulse.get("integrity_errors") or pulse.get("broken_refs") or [_t(VALUE_INTEGRITY_FAILED, language)]
        lines.append(_line(_t(PULSE_BROKEN, language, reasons="; ".join(str(r) for r in reasons[:3])), limit=600))
    handshake = report.get("mcp_handshake")
    if isinstance(handshake, dict) and handshake.get("ok") is False:
        err = handshake.get("error") or _t(VALUE_UNKNOWN_ERROR, language)
        lines.append(_line(_t(MCP_HANDSHAKE_FAILED, language, error=err), limit=600))
    return lines


def not_working(report: dict, language: str = "en") -> list[str]:
    """Optional parts that are set up and do not work: configured models and their servers, an installed client whose
    contract fails. They never change the exit code (#313)."""
    lines = []
    knowledge = report.get("knowledge_agent")
    ollama = report.get("ollama") or {}
    ollama_down = ollama.get("available") is False and not ollama.get("refused")  # refused: nothing was asked
    if knowledge == KNOWLEDGE_DISABLED:
        pass  # no models are configured, which init said and how to get them: not a fault (#274)
    elif ollama_down:
        lines.append(_t(OLLAMA_DOWN, language))
    else:
        for role in ("chat", "embedding"):
            if ollama.get(f"{role}_model_installed") is False:
                template = _ROLE_DOWNLOAD_TEMPLATES.get(role)
                if template:
                    lines.append(_line(_t(template, language)))
                else:
                    lines.append(_line(_t(MODEL_NOT_DOWNLOADED, language, role=role)))
    for role, model in sorted((report.get("memory_models") or {}).items()):
        if knowledge == KNOWLEDGE_DISABLED:
            break
        if not isinstance(model, dict) or model.get("reachable") is not False:
            continue
        if model.get("refused"):  # the address was refused, not asked: the refusal says why, once for both roles
            refusal = _line(_say_value(model.get("error"), language), limit=600)
            if refusal not in lines:
                lines.append(refusal)
            continue
        if ollama_down and ollama.get("url") and _address(model.get("base_url")) == _address(ollama["url"]):
            continue  # the same server as the Ollama line above: one cause, one line
        url = model.get("base_url") or _t(VALUE_ITS_ADDRESS, language)
        template = _ROLE_SERVER_TEMPLATES.get(role)
        if template:
            lines.append(_line(_t(template, language, url=url)))
        else:
            lines.append(_line(_t(MODEL_SERVER_DOWN, language, role=role, url=url)))
    for name, client in sorted((report.get("clients") or {}).items()):
        if isinstance(client, dict) and client.get("installed") and not client.get("verified_resume"):
            lines.append(_line(_t(CLIENT_CONTRACT_FAILED, language, client=name)))
    return lines


def attention(report: dict, language: str = "en") -> list[str]:
    """Everything the report lists as missing or not working: required_missing, then not_working."""
    return required_missing(report, language) + not_working(report, language)


def _engine_present(report: dict, language: str = "en") -> list[str]:
    if report.get("storage_backend") == "sqlite":
        sqlite_info = report.get("sqlite") or {}
        path = sqlite_info.get("db_path") or "state.db"
        return [_t(SQLITE_DATABASE, language, path=path)]
    arcade = report.get("arcadedb") or {}
    if _on_demand(report):
        return [_t(ENGINE_ON_DEMAND, language, url=arcade.get("url") or _t(VALUE_ITS_ADDRESS, language))]
    if not (arcade.get("available") and arcade.get("database_available")) or arcade.get("error") or arcade.get(
            "engine_problem") or arcade.get("version_matches") is False:
        return []
    # Where it runs is said once, by the topology lines at the top (#300).
    return [_t(ENGINE_READY, language, url=arcade.get("url") or _t(VALUE_ITS_ADDRESS, language))]


def _models_on(report: dict) -> bool:
    """Models count as on when configured and nothing about them is listed as missing."""
    ollama = report.get("ollama") or {}
    if report.get("knowledge_agent") or ollama.get("available") is False:
        return False
    if any(ollama.get(f"{role}_model_installed") is False for role in ("chat", "embedding")):
        return False
    return not any(isinstance(model, dict) and model.get("reachable") is False
                   for model in (report.get("memory_models") or {}).values())


def summary(report: dict, language: str = "en") -> list[str]:
    """The lines of the first check: where memory is kept, the topology's three lines, required and present, required and missing, optional
    (off, then on), notes, the full report and the next step. Raises ValueError for a report of another shape."""
    notes = report.get("environment_notes") or []
    if not isinstance(notes, list):  # a string would be read one character at a time
        raise ValueError("environment_notes is not a list")
    missing, broken = required_missing(report, language), not_working(report, language)
    present = _engine_present(report, language)
    writer = report.get("store_writer") or {}
    if writer.get("role") == "reader" and not writer.get("problem") and not _copy_of_the_writer(writer):
        present.append(_t(READER_ROLE, language))  # who writes is in the topology lines above
    elif report.get("service_running"):
        present.append(_t(SERVICE_RUNNING, language, url=report.get("service_url") or _t(VALUE_ITS_ADDRESS, language)))
    else:
        present.append(_t(SERVICE_ON_DEMAND, language))
    off, on = [], []
    knowledge = report.get("knowledge_agent")
    if knowledge == KNOWLEDGE_DISABLED:
        off.append(_t(MODELS_OFF, language))
    elif _models_on(report):
        on.append(_t(MODELS_ON, language))
    tmux = report.get("tmux") or {}
    if tmux:
        status = cockpit_status(tmux, language=language)
        if status:
            hint = _t(platform_hints.hint("tmux_launch"), language).rstrip(".")
            off.append(_t(WORKSPACE_OFF, language, status=status, hint=hint))
        else:
            on.append(_t(WORKSPACE_ON, language))
    for name, client in sorted((report.get("clients") or {}).items(), key=lambda item: (item[0] != "codex", item[0])):
        if not isinstance(client, dict):
            continue
        label = CLIENT_NAMES.get(name, name)
        if client.get("installed") and client.get("verified_resume"):
            on.append(_t(CLIENT_ON, language, client=label, command=name))
        elif not client.get("installed"):
            note = _t(platform_hints.hint("client_note"), language, client=name)
            off.append(_t(CLIENT_OFF, language, client=label, note=note))
    lines = [_line(_t(DATA_DIR, language, data_dir=report.get("data_dir") or _t(VALUE_ITS_DATA_DIR, language)))]
    # Storage, memory models and what runs here: topology's own three lines, the one wording of where things run.
    raw_place = report.get("topology")
    place = raw_place if isinstance(raw_place, dict) else {}
    if language != "en" and {"storage", "models", "this_machine"} <= set(place):
        from cairnmind.cli_cmds.topology import lines as topology_lines
        place_lines = topology_lines(place, language)
    else:
        place_lines = place.get("lines") or []
    lines += [_line(text, limit=1000) for text in place_lines]
    raw_gpu = report.get("gpu")
    gpu = raw_gpu if isinstance(raw_gpu, dict) else {}
    if gpu.get("chip") and gpu.get("memory_gib"):  # only a Mac with an Apple chip has them; Linux and WSL do not
        lines.append(_line(_t(THIS_MAC, language, chip=gpu["chip"], gib=gpu["memory_gib"])))
    lines.append(_t(REQUIRED_PRESENT, language))
    lines += [f"  - {_line(item)}" for item in present]
    if missing:
        lines.append(_t(REQUIRED_MISSING, language))
        lines += [f"  - {item}" for item in missing]
    else:
        lines.append(_t(NOTHING_MISSING, language))
    blockers = report.get("environment_blockers") or []  # listed above as missing
    # A project folder this machine cannot read (#371): a note, never a fault; the exit code does not change.
    folders = [_say_value(e["message"], language) for e in report.get("project_folders") or []
               if isinstance(e, dict) and isinstance(e.get("message"), str)]
    twice = [
        (
            _t(
                IN_REMOVED_PROJECT,
                language,
                project=safe_text(row["project"]),
                id=safe_text(str(row.get("id") or row["project"])),
                vertices=row.get("vertices", 0),
                edges=row.get("edges", 0),
            )
            if row.get("removed")
            else _t(
                IN_PROJECT,
                language,
                project=quote_arg(safe_text(row["project"])),
                vertices=row.get("vertices", 0),
                edges=row.get("edges", 0),
            )
        )
        for row in report.get("graphs_stored_twice") or []
        if isinstance(row, dict) and isinstance(row.get("project"), str)
    ]  # #456
    sqlite_warnings = [
        _say_value(w, language) for w in ((report.get("sqlite") or {}).get("warnings") or []) if isinstance(w, str) and w
    ]
    preflight_warnings = [
        _say_value(w, language) for w in ((report.get("storage_preflight") or {}).get("warnings") or [])
        if isinstance(w, str) and w
    ]
    translated_notes = [_say_value(n, language) for n in notes if n not in blockers]
    preflight_lines = _preflight_summary(report, language)
    for heading, items in ((_t(OPTIONAL_BROKEN, language), broken), (_t(OPTIONAL_OFF, language), off),
                           (_t(OPTIONAL_ON, language), on),
                           (_t(PREFLIGHT_HEADING, language), preflight_lines),
                           (_t(NOTES, language),
                            translated_notes + folders + twice + sqlite_warnings + preflight_warnings)):
        if items:
            lines.append(heading)
            lines += [f"  - {_line(item, limit=900 if item in folders or item in twice else 300)}" for item in items]
    next_step = NEXT_FIX if missing else NEXT_PROJECTS if report.get("projects") else NEXT_START
    lines += [_t(FULL_REPORT, language), _t(next_step, language)]
    return lines


def _preflight_summary(report: dict, language: str = "en") -> list[str]:
    """Concise pre-flight status lines for Memory Pulse, MCP presets, handshake and security guards."""
    items: list[str] = []
    pulse = report.get("pulse")
    if isinstance(pulse, dict) and pulse.get("status") not in (None, "not_checked"):
        status = str(pulse["status"]).upper()
        drift = len(pulse.get("drift_files") or [])
        stale = len(pulse.get("stale_test_tasks") or [])
        degraded = len(pulse.get("degraded_entities") or [])
        items.append(_t(PULSE_SUMMARY, language, status=status, drift=drift, stale=stale, degraded=degraded))
    presets = report.get("mcp_presets")
    if isinstance(presets, list) and presets:
        formatted = []
        for entry in presets:
            if not isinstance(entry, dict) or not entry.get("configured"):
                continue
            client = entry.get("client", _t(VALUE_UNKNOWN, language))
            path = entry.get("path") or ""
            parts = [p for p in re.split(r"[/\\]+", path) if p]
            short = parts[-1] if parts else path
            formatted.append(f"{client} ({short})" if short else str(client))
        if formatted:
            items.append(_t(MCP_CLIENTS_SUMMARY, language, clients=", ".join(formatted)))
    handshake = report.get("mcp_handshake")
    if isinstance(handshake, dict):
        if handshake.get("ok"):
            stdio = _t(STDIO_CLEAN if handshake.get("stdout_clean", True) else STDIO_DIRTY, language)
            items.append(_t(MCP_HANDSHAKE_OK, language, latency=handshake.get("latency_ms", 0), stdio=stdio))
        else:
            err = handshake.get("error") or _t(VALUE_UNKNOWN_ERROR, language)
            items.append(_t(MCP_HANDSHAKE_FAILED_PREFLIGHT, language, error=err))
    guards = report.get("security_guards")
    if isinstance(guards, dict):
        ack = "ON" if guards.get("read_before_write_ack") else "OFF"
        profile = guards.get("snapshot_profile") or _t(VALUE_NONE, language)
        items.append(_t(SECURITY_GUARDS_SUMMARY, language, ack=ack, profile=profile))
    return items


def _language_for_report(report: dict) -> str:
    data_dir = report.get("data_dir")
    if not isinstance(data_dir, str) or not data_dir:
        return "en"
    path = Path(data_dir)
    if not path.is_dir():
        return "en"
    try:
        from cairnmind.config import Settings
        from cairnmind.terminal.terminal_i18n import language_for
        return language_for(Settings.load(path))
    except (OSError, ValueError):
        return "en"


def _read_stdin_utf8() -> str:
    """Read UTF-8 JSON from stdin cleanly even when Windows PowerShell 5.1 prepends a UTF-8 BOM on cp1250."""
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is not None:
        return buffer.read().decode("utf-8-sig", errors="replace")
    return sys.stdin.read().lstrip("\ufeff")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--language", choices=("en", "pl"), default=None)
    parser.add_argument("--init-marks", action="store_true")
    args, _unknown = parser.parse_known_args(argv)
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        with suppress(AttributeError, ValueError):
            reconfigure(errors="replace")
    language = args.language or "en"
    raw = _read_stdin_utf8()
    if args.init_marks:
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return 1
        if not isinstance(data, dict):
            return 1
        marks = data.get("confirmations_before_rule")
        if isinstance(marks, dict):
            print(INIT_MARKED.format(marked=marks["marked_as_a_persons"], left=marks["still_before_the_rule"]))
        return 0
    try:
        report = json.loads(raw)
        if not isinstance(report, dict) or not report.keys() >= REPORT_KEYS:
            # Any other object, even {}, is not a report that found nothing (#244).
            raise ValueError("not a doctor report")
        effective_language = args.language or _language_for_report(report)
        lines = summary(report, language=effective_language)
    except (ValueError, AttributeError, TypeError):  # a report of another shape: a sentence, never a traceback
        print(f"{_t(REPORT_UNREADABLE, language)} {_t(FULL_REPORT, language)}")
        return 0
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
