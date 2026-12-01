"""A restore that holds the engine's memory in bounds, whatever the size of the store (#362).

What the trial found: every request of a restore was already small (a group of at most 250 rows or 1 MiB, #219),
but the whole restore was one transaction, and the engine keeps the pages a transaction changed in its heap until
the commit. Writing the rows of a store of this repository's size held about 1 GB, deleting the old ones about 0.9 GB:
on the engine's default heap of 1 GB the restore ran out of memory every time.

Here the old rows are deleted, and the backup's rows written, in transactions of at most ``ROWS_PER_TRANSACTION``
rows or ``BYTES_PER_TRANSACTION`` of text. One transaction no longer makes the restore all or nothing, so a
mark does: before the first row is deleted, a row ``restore_unfinished`` of ``devbrain_meta`` (the store's own
metadata, which no backup carries and no restore deletes, and which every installation of a shared store sees)
names the backup, the safety copy ``before-restore-*`` and the digest of that copy.

- A restore that fails puts the store back from the safety copy and removes the mark: the store holds the backup
  or what it held before, and the error says which. When the mark was unreadable at the start, what the store holds
  is not known: nothing is copied or put back, and the store stays refused until a restore succeeds.
- A restore that is cut off or killed, or whose undo failed too, leaves the mark. Every opening of the store is
  refused, for a writer and a reader, with the sentence that names both files and both commands, until
  `cairnmind restore` finishes it (``Store(for_restore=True)`` is the only opening that passes).

The English sentences are the source; ``MESSAGES`` holds their Polish.
"""
from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from typing import Any, NoReturn
from uuid import uuid4

from cairnmind.pal.terminal_safe import safe_text
from cairnmind.storage.arcade import RESTORE_COMMIT_TIMEOUT
from cairnmind.storage.graph_transactions import BoundedTransactions
from cairnmind.storage.sql import utc_now
from cairnmind.storage.store_readonly import StoreNotReady

MARK = "restore_unfinished"  # the name of the row of devbrain_meta
ROWS_PER_TRANSACTION = 5000
BYTES_PER_TRANSACTION = 8 << 20
# A transaction that has been open this long is committed, and a delete that took this long halves the next ones:
# the bound follows from time as well as from rows and bytes, so no request of a restore nears the client's wait
# (arcade.REQUEST_TIMEOUT, and RESTORE_COMMIT_TIMEOUT for a commit of the restore) on a slow link or a loaded server.
TIME_PER_TRANSACTION = 5.0
MIN_ROWS_PER_DELETE = 100
JOURNAL_TYPES = ("journal_state", "journal_events")

# The way out from any installation: a restore that finishes is the only thing that clears the mark, and any valid
# backup does it. Taking the writer role is a person's act that a marked store allows (store_writer.take_over_at).
_ELSEWHERE = (" From another installation of this store, or when that one is gone for good, run `cairnmind store "
              "takeover --yes` there and then `cairnmind restore FILE` with any valid backup: a restore that finishes "
              "removes the mark.")
_ELSEWHERE_PL = (" Z innej instalacji tego magazynu albo gdy tamtej już nie ma, uruchom tam `cairnmind store takeover "
                 "--yes`, a potem `cairnmind restore PLIK` z dowolną poprawną kopią zapasową: przywracanie, które się "
                 "zakończy, usuwa znacznik.")
UNFINISHED = (
    "A restore of this store did not finish: it began at {started_at} on installation {installation}, from {backup}. "
    "Until a restore finishes, the store holds only part of that backup and no command uses it. On the installation "
    "that writes this store, run `cairnmind restore {backup}` to finish it, or `cairnmind restore {before}` to go back "
    "to the rows the store held before (that file is in the backups of installation {before_installation})." + _ELSEWHERE)
UNDO_UNFINISHED = (
    "A restore of this store failed, and putting the store back did not finish either: it began at {started_at} on "
    "installation {installation}, from {backup}. Until a restore finishes, no command uses the store. On the "
    "installation that writes this store, run `cairnmind restore {before}` to go back to the rows the store held "
    "before (that file is in the backups of installation {before_installation}), or `cairnmind restore {backup}` to "
    "restore that backup." + _ELSEWHERE)
UNREADABLE = (
    "This store carries a mark of an unfinished restore that cannot be read, so no command uses it. On the "
    "installation that writes this store, restore a whole backup with `cairnmind restore FILE`; the copies made before "
    "earlier restores are in backups/ of its data directory (before-restore-*)." + _ELSEWHERE)
UNDONE = "{error} The restore stopped, and the store was put back as it was before, from {before}."
NOTHING_CHANGED = "{error} The restore stopped before it changed any row: the store is as it was."
MARK_KEPT = (
    "{error} The restore stopped before it changed any row, but its mark could not be removed ({mark_error}). Until a "
    "restore finishes, no command uses the store: run `cairnmind restore {backup}` again to remove it.")
MARK_NOT_CLEARED = (
    "Every row of the backup was written, but the mark of the restore could not be removed ({error}). Until a restore "
    "finishes, no command uses the store: run `cairnmind restore {backup}` again to remove it.")
UNKNOWN_STATE = (
    "{error} The restore stopped. The mark of an earlier, unfinished restore could not be read, so what the store holds "
    "is not known and it was not put back. No command uses the store: run `cairnmind restore FILE` again with a whole "
    "backup.")
NOT_UNDONE = (
    "{error} The restore stopped, and putting the store back from {before} failed too ({undo_error}). Until a restore "
    "finishes, no command uses the store: run `cairnmind restore {before}` to go back to the rows the store held "
    "before, or `cairnmind restore {backup}` to restore that backup again.")
NO_UNDO = (
    "{error} The restore stopped. The copy from before the first, unfinished restore ({before}) is not on this machine, "
    "so the store was not put back. Until a restore finishes, no command uses the store: run `cairnmind restore "
    "{backup}` again, or restore another whole backup.")
COPY_CHANGED = ("the copy {before} changed after the restore wrote it, so it is not used to put the store back")
# What a person is told when the engine fails during a restore: what happened, then where its heap is set.
MEMORY_SEEN = "The database engine ran out of memory (Java heap space)."
MEMORY_MAYBE = ("The database engine failed or stopped answering; if its log names OutOfMemoryError or \"Available heap "
                "RAM is critically low\", it ran out of memory.")
_FIXED_HEAP = ("has a heap of 1 GB (-Xmx1024m) that this release has no setting to change. A restore commits every "
               "5,000 rows or 8 MiB of text, so the heap it needs does not follow the size of the store: if this happens "
               "again, report it with the size of the store, or restore on a server with a larger heap "
               "(docs/DEPLOYMENT.md, What to change, Memory).")
WHERE_NATIVE = "Its log is {log}. The engine Cairnmind starts on this machine " + _FIXED_HEAP
WHERE_DOCKER = "Its log: `docker logs {container}`. The container Cairnmind starts " + _FIXED_HEAP
WHERE_SERVER = ("Its log is the server's own (for deploy/kubernetes: `kubectl -n cairnmind-db logs "
                "statefulset/arcadedb`). To give the server more memory, add -Xmx4g to ARCADEDB_JAVA_OPTS and raise the "
                "container's memory limit with it, as docs/DEPLOYMENT.md says under What to change, Memory.")
_FIXED_HEAP_PL = ("ma stertę 1 GB (-Xmx1024m), której to wydanie nie pozwala zmienić. Przywracanie zatwierdza co 5000 "
                  "wierszy albo 8 MiB tekstu, więc potrzebna mu sterta nie rośnie z rozmiarem magazynu: jeśli to się "
                  "powtórzy, zgłoś to z rozmiarem magazynu albo przywróć na serwerze z większą stertą (docs/DEPLOYMENT.md, "
                  "What to change, Memory).")
MESSAGES = {
    MEMORY_SEEN: "Silnikowi bazy danych zabrakło pamięci (Java heap space).",
    MEMORY_MAYBE: ("Silnik bazy danych zawiódł albo przestał odpowiadać; jeśli jego dziennik wymienia "
                   "OutOfMemoryError albo \"Available heap RAM is critically low\", zabrakło mu pamięci."),
    WHERE_NATIVE: "Jego dziennik to {log}. Silnik, który Cairnmind uruchamia na tym komputerze, " + _FIXED_HEAP_PL,
    WHERE_DOCKER: "Jego dziennik: `docker logs {container}`. Kontener, który Cairnmind uruchamia, " + _FIXED_HEAP_PL,
    WHERE_SERVER: ("Jego dziennik to dziennik samego serwera (dla deploy/kubernetes: `kubectl -n cairnmind-db logs "
                   "statefulset/arcadedb`). Aby dać serwerowi więcej pamięci, dopisz -Xmx4g do ARCADEDB_JAVA_OPTS i "
                   "razem z tym podnieś limit pamięci kontenera, tak jak mówi docs/DEPLOYMENT.md w części What to "
                   "change, Memory."),
    UNDONE: "{error} Przywracanie zostało przerwane, a magazyn przywrócono do stanu sprzed niego, z pliku {before}.",
    NOTHING_CHANGED: "{error} Przywracanie zostało przerwane, zanim zmieniło jakikolwiek wiersz: magazyn jest taki, jaki był.",
    MARK_KEPT: (
        "{error} Przywracanie zostało przerwane, zanim zmieniło jakikolwiek wiersz, ale nie udało się usunąć jego "
        "znacznika ({mark_error}). Dopóki jakieś przywracanie się nie zakończy, żadne polecenie nie używa magazynu: "
        "uruchom ponownie `cairnmind restore {backup}`, aby go usunąć."),
    MARK_NOT_CLEARED: (
        "Zapisano każdy wiersz kopii, ale nie udało się usunąć znacznika przywracania ({error}). Dopóki jakieś "
        "przywracanie się nie zakończy, żadne polecenie nie używa magazynu: uruchom ponownie `cairnmind restore "
        "{backup}`, aby go usunąć."),
    UNKNOWN_STATE: (
        "{error} Przywracanie zostało przerwane. Znacznika wcześniejszego, niedokończonego przywracania nie dało się "
        "odczytać, więc nie wiadomo, co zawiera magazyn, i nie przywrócono go. Żadne polecenie nie używa magazynu: "
        "uruchom ponownie `cairnmind restore PLIK` z całą kopią zapasową."),
    NOT_UNDONE: (
        "{error} Przywracanie zostało przerwane i przywrócenie magazynu z pliku {before} też się nie powiodło "
        "({undo_error}). Dopóki jakieś przywracanie się nie zakończy, żadne polecenie nie używa magazynu: uruchom "
        "`cairnmind restore {before}`, aby wrócić do wierszy sprzed przywracania, albo `cairnmind restore {backup}`, aby "
        "ponownie przywrócić tamtą kopię."),
    NO_UNDO: (
        "{error} Przywracanie zostało przerwane. Kopii sprzed pierwszego, niedokończonego przywracania ({before}) nie "
        "ma na tym komputerze, więc magazynu nie przywrócono. Dopóki jakieś przywracanie się nie zakończy, żadne "
        "polecenie nie używa magazynu: uruchom ponownie `cairnmind restore {backup}` albo przywróć inną pełną kopię."),
    COPY_CHANGED: (
        "kopia {before} zmieniła się po tym, jak przywracanie ją zapisało, więc nie posłuży do przywrócenia magazynu"),
    UNFINISHED: (
        "Przywracanie tego magazynu nie zostało dokończone: zaczęło się {started_at} w instalacji {installation}, z "
        "pliku {backup}. Dopóki jakieś przywracanie się nie zakończy, magazyn zawiera tylko część tej kopii i żadne "
        "polecenie go nie używa. W instalacji, która zapisuje ten magazyn, uruchom `cairnmind restore {backup}`, aby je "
        "dokończyć, albo `cairnmind restore {before}`, aby wrócić do wierszy sprzed przywracania (ten plik jest w "
        "kopiach zapasowych instalacji {before_installation})." + _ELSEWHERE_PL),
    UNDO_UNFINISHED: (
        "Przywracanie tego magazynu nie powiodło się i przywrócenie poprzedniego stanu też nie zostało dokończone: "
        "zaczęło się {started_at} w instalacji {installation}, z pliku {backup}. Dopóki jakieś przywracanie się nie "
        "zakończy, żadne polecenie nie używa magazynu. W instalacji, która zapisuje ten magazyn, uruchom `cairnmind "
        "restore {before}`, aby wrócić do wierszy sprzed przywracania (ten plik jest w kopiach zapasowych instalacji "
        "{before_installation}), albo `cairnmind restore {backup}`, aby przywrócić tamtą kopię." + _ELSEWHERE_PL),
    UNREADABLE: (
        "Ten magazyn ma znacznik niedokończonego przywracania, którego nie da się odczytać, więc żadne polecenie go "
        "nie używa. W instalacji, która zapisuje ten magazyn, przywróć całą kopię poleceniem `cairnmind restore "
        "PLIK`; kopie zrobione przed wcześniejszymi przywracaniami są w backups/ jej katalogu danych "
        "(before-restore-*)." + _ELSEWHERE_PL),
}

_TEXT_FIELDS = ("backup", "before", "installation_id", "before_installation", "started_at")
# Every failure is undone or leaves the mark, none passes as it was (#362): MemoryError and a programming error too.
_MARK_ERRORS = _RESTORE_ERRORS = (Exception,)


class RestoreFailed(ValueError):
    """A restore that stopped; the message says whether the store was put back."""


class RestoreUnfinished(StoreNotReady):
    """The store carries the mark of a restore that did not finish; ``mark`` is empty when it cannot be read."""

    def __init__(self, message: str, mark: dict[str, Any]) -> None:
        super().__init__(message)
        self.mark = mark


def unfinished(reader: Any) -> dict[str, Any] | None:
    """The mark of an unfinished restore, None when there is none, and {} when a row is there that cannot be read.

    The row may have been written by another installation, so every field is checked here."""
    from cairnmind.storage.storage_query import db_find
    rows = db_find(reader, "devbrain_meta", {"name": MARK})
    if not rows:
        return None
    if len(rows) != 1:
        return {}
    row = rows[0]
    mark = {key: row.get(key) for key in (*_TEXT_FIELDS, "before_sha256", "undoing")}
    if (not all(isinstance(val := mark[key], str) and 1 <= len(val) <= 4096 and "\0" not in val
                for key in _TEXT_FIELDS)
            or not isinstance(mark["before_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", mark["before_sha256"])
            or not isinstance(mark["undoing"], bool)):
        return {}
    return mark


def refusal(mark: dict[str, Any]) -> str:
    if not mark:
        return UNREADABLE
    template = UNDO_UNFINISHED if mark["undoing"] else UNFINISHED
    return template.format(started_at=safe_text(mark["started_at"]), installation=safe_text(mark["installation_id"]),
                           backup=safe_text(mark["backup"]), before=safe_text(mark["before"]),
                           before_installation=safe_text(mark["before_installation"]))


def refuse_if_unfinished(reader: Any) -> None:
    mark = unfinished(reader)
    if mark is not None:
        raise RestoreUnfinished(refusal(mark), mark)


def write_mark(store: Any, mark: dict[str, Any]) -> None:
    from cairnmind.storage.storage_query import db_find_one, db_insert_document, db_update_where
    with store.transaction(RESTORE_COMMIT_TIMEOUT) as tx:
        if hasattr(tx, "require_fence"):
            tx.require_fence()
        if db_find_one(tx, "devbrain_meta", {"name": MARK}):
            db_update_where(tx, "devbrain_meta", set_fields=mark, where={"name": MARK})
        else:
            db_insert_document(tx, "devbrain_meta", {"name": MARK, **mark})


def clear_mark(store: Any) -> None:
    from cairnmind.storage.storage_query import db_delete_where
    with store.transaction(RESTORE_COMMIT_TIMEOUT) as tx:
        if hasattr(tx, "require_fence"):
            tx.require_fence()
        db_delete_where(tx, "devbrain_meta", {"name": MARK})


class Batches(BoundedTransactions):
    """The open transaction of the write phase: ``wrote`` counts what went into it and, at the bound, commits it.

    Each transaction resets the journal, as the one transaction of a restore did: that is what lets the graph be
    written in groups, and what leaves the journal free of single rows. The mechanics are the indexer's
    (graph_transactions.BoundedTransactions); the bounds are the restore's own, because of the client's wait."""
    timeout = (RESTORE_COMMIT_TIMEOUT,)

    def begin(self, tx: Any) -> None:
        from cairnmind.storage.journal import Journal
        Journal.reset(tx, reason="restore")

    def full(self) -> bool:
        return (self.rows >= ROWS_PER_TRANSACTION or self.size >= BYTES_PER_TRANSACTION
                or time.monotonic() - self.opened >= TIME_PER_TRANSACTION)


def clear(store: Any, types: list[str], *, on_change: Any = None) -> None:
    """Delete every row of ``types``, in order, at most ``ROWS_PER_TRANSACTION`` rows and ``TIME_PER_TRANSACTION``
    seconds per transaction; a delete that was slow makes the next ones smaller."""
    from cairnmind.storage.journal import Journal
    from cairnmind.storage.storage_query import db_delete_where
    types, limit = list(types), ROWS_PER_TRANSACTION
    while types:
        with store.transaction(RESTORE_COMMIT_TIMEOUT) as tx:
            Journal.reset(tx, reason="restore")
            budget, opened = limit, time.monotonic()
            while types and budget:
                started = time.monotonic()
                result = db_delete_where(tx, types[0], limit=budget)
                count = result[0].get("count") if isinstance(result, list) and result and isinstance(result[0], dict) else None
                if type(count) is not int or not 0 <= count <= budget:
                    raise RuntimeError("The database did not say how many rows of a restore it deleted")
                budget -= count
                if budget:  # fewer than asked: this type is empty now
                    types.pop(0)
                now = time.monotonic()
                if now - started >= TIME_PER_TRANSACTION:
                    limit = max(MIN_ROWS_PER_DELETE, limit // 2)
                if now - opened >= TIME_PER_TRANSACTION:
                    break
        if on_change is not None:
            on_change()


def _file_sha256(path: Path) -> str:
    """The digest ``backup_reader.StreamedBackup`` reads from the file's bytes."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while block := handle.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def _engine_log(settings: Any) -> Path:
    return settings.data_dir / "arcade" / "engine.log"


def _log_size(settings: Any) -> int | None:
    """The size of the managed native engine's log now, to read what it says during the restore; None when there is
    no such log to read (a server, a container) or it cannot be asked."""
    from cairnmind.storage.database_mode import connect_only
    if connect_only(settings) or settings.engine_mode == "docker":
        return None
    try:
        return _engine_log(settings).stat().st_size
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def _log_names_memory(settings: Any, offset: int) -> bool:
    try:
        with _engine_log(settings).open("rb") as handle:
            size = handle.seek(0, 2)
            start = offset if offset <= size else 0  # a smaller log was rotated: read it from its start
            handle.seek(max(start, size - (4 << 20)))
            return b"OutOfMemoryError" in handle.read()
    except OSError:
        return False


def memory_hint(exc: BaseException, settings: Any, offset: int | None) -> str | None:
    """Say that the engine ran out of memory, or may have, and where its heap is set; None for any other error.

    Only an answer of 500 and a dropped or unanswered request are what an engine out of memory gives (in production
    mode it says only "Internal error"); `offset` is the engine's log size when the restore began."""
    from cairnmind.storage.arcade import ArcadeError
    from cairnmind.storage.database_mode import connect_only
    if not isinstance(exc, ArcadeError) or exc.status_code not in (500, None):
        return None
    server, docker = connect_only(settings), settings.engine_mode == "docker"
    seen = ("heap space" in str(exc) or "OutOfMemoryError" in exc.exception_name
            or (not server and not docker and offset is not None and _log_names_memory(settings, offset)))
    if server:
        where = WHERE_SERVER
    elif docker:
        from cairnmind.storage.engine_docker import container_name
        where = WHERE_DOCKER.format(container=container_name(settings))
    else:
        where = WHERE_NATIVE.format(log=_engine_log(settings))
    return f"{MEMORY_SEEN if seen else MEMORY_MAYBE} {where}"


def _described(exc: BaseException, settings: Any, offset: int | None) -> str:
    text = str(exc).strip() or type(exc).__name__
    text = text if text.endswith((".", "!", "?", ")")) else text + "."
    hint = memory_hint(exc, settings, offset)
    return f"{text} {hint}" if hint else text


def staged_restore(store: Any, source: Any, path: Path, claims: Any) -> None:
    """Replace the store with the validated backup `source` (read from `path`), as one outcome: the backup, or the
    store as it was. Called by ``Store.restore`` once the writer is known."""
    # The writer lock is held from here to the end, as the one transaction of 0.12.0 held it: another command of this
    # installation waits, instead of committing between two transactions of the restore.
    with store.held():
        _staged(store, source, path, claims)
    store._unfinished_restore = False


def _staged(store: Any, source: Any, path: Path, claims: Any) -> None:
    from cairnmind.config import BACKUP_SUFFIXES
    offset = _log_size(store.settings)
    found = unfinished(store.client)
    unknown = found == {}  # a row that cannot be read: what the store holds is not known, so there is nothing to put back
    if unknown:
        mark = None  # the unreadable row stays, and keeps the store refused, until a restore succeeds
    else:
        if found:
            # Finishing an unfinished restore: the copy to go back to is the one from before it, not its half store.
            before, before_sha256 = Path(found["before"]), found["before_sha256"]
            copy_on = found["before_installation"]
        else:
            before = store.data_dir / "backups" / f"before-restore-{uuid4().hex}{BACKUP_SUFFIXES[0]}"
            store.backup(before)
            before_sha256, copy_on = _file_sha256(before), store.installation.id
        mark = {"backup": str(path), "before": str(before), "before_sha256": before_sha256,
                "installation_id": store.installation.id, "before_installation": copy_on, "started_at": utc_now(),
                "undoing": False}
        write_mark(store, mark)
    store.restore_changed = False
    try:
        store._restore_from(source, claims)
    except _RESTORE_ERRORS as exc:
        error = _described(exc, store.settings, offset)
        if unknown or mark is None:
            raise RestoreFailed(UNKNOWN_STATE.format(error=error)) from exc
        if found is None and not store.restore_changed:
            try:
                clear_mark(store)  # failed before the first delete: the store was never touched, so nothing to undo
            except _MARK_ERRORS as second:
                raise RestoreFailed(MARK_KEPT.format(error=error, backup=safe_text(path),
                                                     mark_error=_described(second, store.settings, None).rstrip("."))) from exc
            raise RestoreFailed(NOTHING_CHANGED.format(error=error)) from exc
        _undo(store, mark, error, exc)
    try:
        clear_mark(store)
    except _MARK_ERRORS as exc:
        raise RestoreFailed(MARK_NOT_CLEARED.format(
            error=_described(exc, store.settings, None).rstrip("."), backup=safe_text(path))) from exc


def _undo(store: Any, mark: dict[str, Any], error: str, cause: BaseException) -> NoReturn:
    """Put the store back from the copy made before the restore, then raise ``RestoreFailed`` saying so."""
    from cairnmind.storage.backup_reader import opened_backup
    from cairnmind.store import RESTORE_TYPES
    before, backup = Path(mark["before"]), safe_text(mark["backup"])
    if not before.is_file():
        raise RestoreFailed(NO_UNDO.format(error=error, before=safe_text(before), backup=backup)) from cause
    try:
        write_mark(store, {**mark, "undoing": True})
        with opened_backup(before, store._validated_backup, RESTORE_TYPES) as copy:
            # The copy is this store's own state, written by this restore and checked by its digest, not a foreign
            # backup: nothing in it becomes a claim (#214), and the one-time upgrade step does not run.
            if copy.digest != mark["before_sha256"]:
                raise ValueError(COPY_CHANGED.format(before=safe_text(before)))
            store._restore_from(copy, None)
        clear_mark(store)
    except _RESTORE_ERRORS as second:
        raise RestoreFailed(NOT_UNDONE.format(error=error, undo_error=_described(second, store.settings, None).rstrip("."),
                                              before=safe_text(before), backup=backup)) from cause
    from cairnmind.storage.restore_claims import vectors_template
    jobs = store.embed_jobs_requeued
    said = UNDONE.format(error=error, before=safe_text(before))
    # The copy holds no vectors: say what happens to the pending jobs as a finished restore does, by the setting.
    raise RestoreFailed(f"{said} {vectors_template(store.settings).format(jobs=jobs)}" if jobs else said) from cause


def replace(store: Any, source: Any, claims: Any) -> int | None:
    """Delete every row of the store and write the backup's, in transactions of bounded size.

    Returns how many embed jobs were set back to pending (Store._requeue_embed_jobs). A failure leaves the store
    part way: ``staged_restore`` is what puts it back."""
    from cairnmind.storage.restore_groups import write_restored
    from cairnmind.storage.storage_query import db_find
    from cairnmind.store import DOCUMENT_TYPES
    # ArcadeDB keeps each vector index in a type of its own; SQLite keeps every vector in `embeddings`, cleared below.
    vectors = [] if store.backend.backend_kind == "sqlite" else [
        row["type_name"] for row in db_find(store, "vector_indexes", columns=("type_name",))
        if str(row.get("type_name", "")).startswith("vector_")]
    # The journal's own rows are rewritten by every commit of a reset (journal.JournalTransaction.flush).
    def _mark_changed() -> None:
        store.restore_changed = True

    clear(
        store,
        [*vectors, "edges", "nodes", *(name for name in reversed(DOCUMENT_TYPES) if name not in JOURNAL_TYPES)],
        on_change=_mark_changed,
    )
    if store.backend.backend_kind == "sqlite":
        if getattr(store.backend, "sqlite_vec_loaded", False):
            from cairnmind.storage.sqlite_vectors import drop_all_vec0_tables

            with store.transaction(RESTORE_COMMIT_TIMEOUT) as tx:
                if hasattr(tx, "require_fence"):
                    tx.require_fence()
                drop_all_vec0_tables(store.backend._conn())
        store.backend._vec0_synced.clear()
    batches = Batches(store)
    try:
        write_restored(store, batches, source, claims)
        requeued = store._requeue_embed_jobs(batches)
        batches.commit()
    except BaseException:
        batches.abandon()
        raise
    return requeued
