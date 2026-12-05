"""The sentences of a storage migration, in English (the source) and Polish (``MESSAGES``, for the terminal catalog).

``migration.py`` raises its refusals with these as ``Said`` sentences (storage/said.py): the English text stays the text
of the exception, and ``cairnmind migrate`` says the same sentence, with the same values, in the language of the
workspace's setting. The technical lines inside a sentence (collection names, counts, digests) are not translated.
"""
from __future__ import annotations

TARGET_UNREACHABLE = "Target ArcadeDB server at {url} is unreachable: {reason}"
SOURCE_IN_USE = (
    "The data are already in the new database, but {name} is still open in another process, so it was not archived and "
    "nothing was lost. Close that process (stop the service), then run `cairnmind migrate --resume` to finish the "
    "cleanup.")
ABORT_IN_SESSION = "cairnmind migrate --abort cannot run inside a coding session; run it from your own shell."
NO_MIGRATION_TO_ABORT = "No in-progress or interrupted migration found to abort."
LOCK_HELD_BY_ANOTHER_PROCESS = "Another migration process currently holds migration.lock."
CUTOVER_DONE = (
    "The configuration already names the target of this migration: its copy was verified and the cutover happened, so "
    "there is no partial target to discard. Nothing was removed. Run `cairnmind migrate --resume` to finish the cleanup.")
IN_SESSION = "cairnmind migrate cannot run inside a coding session; run it from your own shell."
INVALID_BATCH_SIZE = "batch_size must be >= 1."
NO_CHECKPOINT_TO_RESUME = "No interrupted migration checkpoint found to resume."
MIGRATION_PENDING = (
    "An unfinished migration ({migration_id}) exists. Use `cairnmind migrate --resume` to finish it or "
    "`cairnmind migrate --abort` to discard it.")
INVALID_TARGET = "Choose --to server or --to sqlite."
ALREADY_ON_SERVER = "Current storage backend is already ArcadeDB server; nothing to migrate to server."
ALREADY_ON_SQLITE = "Current storage backend is already embedded SQLite; nothing to migrate to sqlite."
INVALID_NAMESPACE = "Invalid target namespace: {namespace!r}"
MIGRATION_RUNNING = "Another migration is currently running (migration.lock is held)."
SOURCE_MISSING = "Source SQLite database does not exist at {path}."
NOT_ENOUGH_DISK = (
    "Insufficient free disk space in {directory}: {free} bytes free, need at least {required} bytes (>= 2x source size).")
SQLITE_LIMITS_EXCEEDED = (
    "Source database exceeds embedded SQLite scale limits ({breaches}). Pass --force to migrate to SQLite anyway.")
BREACH_SIZE = "size {size} MB > 500 MB"
BREACH_FILES = "files {count} > {limit}"
BREACH_EDGES = "edges {count} > {limit}"
TARGET_NOT_EMPTY = (
    "Target database is not empty ({names}). Use --target-namespace NAME or --overwrite to replace it.")
TARGET_NOT_WRITER = (
    "Target database belongs to another installation; choose another --target-namespace or run "
    "`cairnmind store takeover --yes` on the target first.")
PARITY_FAILED = "Parity verification failed before cutover; config.json was not modified: {details}"
CLEANUP_FAILED = (
    "Could not remove the partial target store while aborting the migration; migration-state.json was kept so the "
    "active backend stays pinned to the source."
)
PARITY_META_DIFFERS = "{collection}: the rows kept beside the collections differ"
# What `cairnmind migrate` prints.
ABORTED = "Aborted migration {migration_id}; source store and config.json were left untouched."
MIGRATED = "Migrated {rows} rows across {collections} collections ({source} -> {target}), SHA-256 {sha}."
ARCHIVED = "Archived previous SQLite database to {path}."
SOURCE_WAS_READ_ONLY = "Source role was reader: {count} confirmation(s) were downgraded to migration claims."
USE_ABORT_ALONE = "Use --abort by itself, without --to or --resume."
USE_RESUME_WITHOUT_TO = "Use --resume without --to; the direction is read from the saved checkpoint."
SPECIFY_WHAT_TO_DO = "Specify --to server, --to sqlite, --resume, or --abort."
RESUME_DB_PATH_MISMATCH = (
    "Interrupted migration is bound to SQLite database {expected}; omit --db-path or pass that path.")
MEMORY_DB_UNSUPPORTED = (
    "In-memory SQLite (`:memory:`) cannot be used as a migration source or target; "
    "pass a file path to --db-path or omit it."
)

MESSAGES = {
    TARGET_UNREACHABLE: "Docelowy serwer ArcadeDB pod adresem {url} jest nieosiągalny: {reason}",
    SOURCE_IN_USE: (
        "Dane są już w nowej bazie, ale plik {name} jest nadal otwarty w innym procesie, więc nie został "
        "zarchiwizowany i nic nie przepadło. Zamknij ten proces (zatrzymaj usługę), potem uruchom `cairnmind migrate "
        "--resume`, aby dokończyć porządkowanie."),
    ABORT_IN_SESSION: (
        "cairnmind migrate --abort nie może działać w sesji programistycznej; uruchom to polecenie we własnym terminalu."),
    NO_MIGRATION_TO_ABORT: "Nie znaleziono migracji w toku ani przerwanej, którą można by anulować.",
    LOCK_HELD_BY_ANOTHER_PROCESS: "Plik migration.lock jest zajęty przez inny proces migracji.",
    CUTOVER_DONE: (
        "Konfiguracja już wskazuje cel tej migracji: kopia danych została zweryfikowana i przełączenie nastąpiło, więc "
        "nie ma częściowego celu do odrzucenia. Nic nie zostało usunięte. Uruchom `cairnmind migrate --resume`, aby "
        "dokończyć porządkowanie."),
    IN_SESSION: "cairnmind migrate nie może działać w sesji programistycznej; uruchom to polecenie we własnym terminalu.",
    INVALID_BATCH_SIZE: "batch_size musi wynosić co najmniej 1.",
    NO_CHECKPOINT_TO_RESUME: "Nie znaleziono punktu kontrolnego przerwanej migracji do wznowienia.",
    MIGRATION_PENDING: (
        "Istnieje niedokończona migracja ({migration_id}). Użyj `cairnmind migrate --resume`, aby ją dokończyć, albo "
        "`cairnmind migrate --abort`, aby ją odrzucić."),
    INVALID_TARGET: "Wybierz --to server albo --to sqlite.",
    ALREADY_ON_SERVER: "Magazyn to już serwer ArcadeDB; nie ma czego przenosić na serwer.",
    ALREADY_ON_SQLITE: "Magazyn to już wbudowany SQLite; nie ma czego przenosić do SQLite.",
    INVALID_NAMESPACE: "Niepoprawna docelowa przestrzeń nazw: {namespace!r}",
    MIGRATION_RUNNING: "Inna migracja właśnie trwa (migration.lock jest zajęty).",
    SOURCE_MISSING: "Źródłowa baza danych SQLite nie istnieje pod ścieżką {path}.",
    NOT_ENOUGH_DISK: (
        "Za mało wolnego miejsca na dysku w {directory}: wolnych jest {free} bajtów, potrzeba co najmniej {required} "
        "bajtów (>= 2x rozmiar źródła)."),
    SQLITE_LIMITS_EXCEEDED: (
        "Źródłowa baza danych przekracza limity skali wbudowanego SQLite ({breaches}). Podaj --force, aby mimo to "
        "przenieść ją do SQLite."),
    BREACH_SIZE: "rozmiar {size} MB > 500 MB",
    BREACH_FILES: "pliki {count} > {limit}",
    BREACH_EDGES: "krawędzie {count} > {limit}",
    TARGET_NOT_EMPTY: (
        "Docelowa baza danych nie jest pusta ({names}). Użyj --target-namespace NAZWA albo --overwrite, aby ją "
        "zastąpić."),
    TARGET_NOT_WRITER: (
        "Docelowa baza danych należy do innej instalacji; wybierz inne --target-namespace albo najpierw uruchom "
        "`cairnmind store takeover --yes` na docelowym magazynie."),
    PARITY_FAILED: "Weryfikacja zgodności nie powiodła się przed przełączeniem; config.json nie został zmieniony: {details}",
    CLEANUP_FAILED: (
        "Nie udało się usunąć częściowego celu podczas przerywania migracji; pozostawiono migration-state.json, aby "
        "aktywny magazyn nadal wskazywał źródło."
    ),
    PARITY_META_DIFFERS: "{collection}: wiersze trzymane obok kolekcji różnią się",
    ABORTED: "Anulowano migrację {migration_id}; magazyn źródłowy i config.json pozostały nietknięte.",
    MIGRATED: "Przeniesiono wiersze: {rows}, kolekcje: {collections} ({source} -> {target}), SHA-256 {sha}.",
    ARCHIVED: "Zarchiwizowano poprzednią bazę SQLite do {path}.",
    SOURCE_WAS_READ_ONLY: (
        "Ta instalacja tylko czytała źródło, więc potwierdzenia ({count}) zamieniono na ustalenia migracji."),
    USE_ABORT_ALONE: "Użyj --abort samodzielnie, bez --to ani --resume.",
    USE_RESUME_WITHOUT_TO: "Użyj --resume bez --to; kierunek jest odczytywany z zapisanego punktu kontrolnego.",
    SPECIFY_WHAT_TO_DO: "Podaj --to server, --to sqlite, --resume albo --abort.",
    RESUME_DB_PATH_MISMATCH: (
        "Przerwana migracja jest przypisana do bazy SQLite {expected}; pomiń --db-path albo podaj tę ścieżkę."),
    MEMORY_DB_UNSUPPORTED: (
        "Baza SQLite w pamięci (`:memory:`) nie może być źródłem ani celem migracji; "
        "podaj ścieżkę do pliku w --db-path albo pomiń tę opcję."
    ),
}
