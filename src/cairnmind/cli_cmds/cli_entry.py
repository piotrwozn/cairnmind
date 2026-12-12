"""Lightweight CLI entrypoint with fast paths for `cairnmind hook` and `cairnmind serve`."""
from __future__ import annotations

import json
import os
import sys
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path


def _parse_hook_argv(argv: Sequence[str]) -> tuple[str | None, str] | None:
    """Return ``(data_dir, client)`` only for plain ``hook --client <NAME>`` calls."""
    data_dir: str | None = None
    index = 0
    total = len(argv)
    while index < total:
        arg = argv[index]
        if arg == "hook":
            index += 1
            break
        if arg == "--data-dir" and index + 1 < total and data_dir is None:
            value = argv[index + 1]
            if not value or value.startswith("-"):
                return None
            data_dir = value
            index += 2
            continue
        if arg.startswith("--data-dir=") and data_dir is None:
            value = arg.partition("=")[2]
            if not value or value.startswith("-"):
                return None
            data_dir = value
            index += 1
            continue
        return None
    else:
        return None
    if index >= total:
        return None
    arg = argv[index]
    if arg == "--client" and index + 2 == total:
        client = argv[index + 1]
    elif arg.startswith("--client=") and index + 1 == total:
        client = arg.partition("=")[2]
    else:
        return None
    if not client or client.startswith("-"):
        return None
    return data_dir, client


def _run_hook(data_dir: str | None, client: str) -> None:
    from cairnmind.config import Settings
    from cairnmind.memory.integrations import hook as handle_hook

    try:
        settings = Settings.load(Path(data_dir) if data_dir is not None else None, create=True)
    except (ValueError, OSError):
        from cairnmind.cli import entrypoint as cli_entrypoint
        cli_entrypoint()
        return
    if settings._origin.get("connect_saved"):
        from cairnmind.storage.database_mode import saved_note
        from cairnmind.terminal.terminal_i18n import language_for, tr_said
        print(f"Cairnmind: {tr_said(saved_note(settings), language_for(settings))}", file=sys.stderr)
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        result = handle_hook(settings, payload, client)
        if result:
            print(json.dumps(result, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001 - match cli.hook: never block a client turn
        from cairnmind.pal.terminal_safe import safe_text

        print(f"Cairnmind hook: {safe_text(exc)}", file=sys.stderr)


def _parse_serve_argv(argv: Sequence[str]) -> tuple[str | None, str | None, str | None, bool] | None:
    """Return ``(data_dir, backend, db_path, defer)`` for plain ``serve`` daemon launches."""
    if (os.environ.get("CAIRNMIND_SESSION_ID") or os.environ.get("DEVBRAIN_SESSION_ID") or "").strip():
        return None
    data_dir: str | None = None
    backend: str | None = None
    db_path: str | None = None
    index = 0
    total = len(argv)
    while index < total:
        arg = argv[index]
        if arg == "serve":
            index += 1
            break
        if arg == "--data-dir" and index + 1 < total and data_dir is None:
            value = argv[index + 1]
            if not value or value.startswith("-"):
                return None
            data_dir = value
            index += 2
            continue
        if arg.startswith("--data-dir=") and data_dir is None:
            value = arg.partition("=")[2]
            if not value or value.startswith("-"):
                return None
            data_dir = value
            index += 1
            continue
        if arg == "--backend" and index + 1 < total and backend is None:
            chosen = argv[index + 1].strip().lower()
            if chosen not in {"sqlite", "arcade"}:
                return None
            backend = chosen
            index += 2
            continue
        if arg.startswith("--backend=") and backend is None:
            chosen = arg.partition("=")[2].strip().lower()
            if chosen not in {"sqlite", "arcade"}:
                return None
            backend = chosen
            index += 1
            continue
        if arg == "--db-path" and index + 1 < total and db_path is None:
            value = argv[index + 1]
            if value.startswith("--"):
                return None
            db_path = value
            index += 2
            continue
        if arg.startswith("--db-path=") and db_path is None:
            db_path = arg.partition("=")[2]
            index += 1
            continue
        return None
    else:
        return None
    if index == total:
        return data_dir, backend, db_path, False
    if index + 1 == total and argv[index] == "--defer-background-inference":
        return data_dir, backend, db_path, True
    return None


def _run_serve(
    data_dir: str | None,
    backend: str | None,
    db_path: str | None,
    defer_background_inference: bool,
) -> None:
    from cairnmind.config import Settings

    try:
        settings = Settings.load(
            Path(data_dir) if data_dir is not None else None,
            create=True,
            backend=backend,
            db_path=db_path,
        )
    except (ValueError, OSError):
        from cairnmind.cli import entrypoint as cli_entrypoint
        cli_entrypoint()
        return
    if settings._origin.get("connect_saved"):
        from cairnmind.storage.database_mode import saved_note
        from cairnmind.terminal.terminal_i18n import language_for, tr_said
        print(f"Cairnmind: {tr_said(saved_note(settings), language_for(settings))}", file=sys.stderr)

    import httpx
    import uvicorn

    from cairnmind.agents.ollama import OllamaUnavailable
    from cairnmind.pal import memory_release
    from cairnmind.pal.file_locks import lock_exclusive, open_lock_file, unlock
    from cairnmind.pal.private_files import write_durable_private
    from cairnmind.service import create_app
    from cairnmind.storage.arcade import ArcadeError

    memory_release.limit_arenas()
    address_file = settings.data_dir / "service.json"
    try:
        with open_lock_file(settings.data_dir / "service.lock") as lock:
            try:
                lock_exclusive(lock, blocking=False)
            except BlockingIOError:
                from cairnmind.cli_cmds import io as _io
                _io._INVOCATION["data_dir"] = settings.data_dir
                _io.refuse("The service is already running for this store.")
            try:
                write_durable_private(
                    address_file,
                    json.dumps({"host": settings.host, "port": settings.port, "pid": os.getpid()}),
                    prefix=".service-",
                )
                api = create_app(settings, background_inference=not defer_background_inference)
                cfg = uvicorn.Config(api, host=settings.host, port=settings.port, log_level="info")
                server = uvicorn.Server(cfg)
                api.state.shutdown = lambda: setattr(server, "should_exit", True)
                server.run()
            finally:
                with suppress(OSError):
                    address_file.unlink(missing_ok=True)
                with suppress(OSError):
                    unlock(lock)
    except (ValueError, RuntimeError, OSError, ArcadeError, httpx.HTTPError, OllamaUnavailable) as exc:
        from cairnmind.cli_cmds import io as _io
        from cairnmind.storage.store_writer import StoreNotWriter

        _io._INVOCATION["data_dir"] = settings.data_dir
        if not (isinstance(exc, StoreNotWriter) and str(exc) in _io._NOTICES_SHOWN):
            raw = _io._os_error_text(exc) if isinstance(exc, OSError) else _io.said(exc, settings)
            print(_io._format_cli_stderr("Cairnmind: ", raw), file=sys.stderr, flush=True)
        raise SystemExit(1) from None


def entrypoint(argv: Sequence[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    parsed = _parse_hook_argv(args)
    if parsed is not None:
        _run_hook(*parsed)
        return
    serve_parsed = _parse_serve_argv(args)
    if serve_parsed is not None:
        _run_serve(*serve_parsed)
        return
    from cairnmind.cli import entrypoint as cli_entrypoint
    cli_entrypoint()
