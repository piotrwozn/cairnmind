"""What a person reads right after an upgrade: a store of another schema version, or one another installation writes.

English is the source (``Said`` sentences, storage/said.py: the exception's text is the English one), ``MESSAGES`` holds
the Polish for the terminal catalog.
"""
from __future__ import annotations

NEEDS_UPGRADE = ("The Cairnmind database has schema version {version} and needs the upgrade to {current}; run "
                 "`cairnmind init`, which writes a backup first.")
INCOMPATIBLE = ("Database schema version is incompatible: the database has version {version!r} and this release reads "
                "version {current}.")
SCHEMA_TOO_NEW = ("The SQLite store has schema version {found} and this release reads version {current}; open it with "
                  "the release that wrote it. Nothing was changed.")
READER_REASON = ("This installation only reads this store: installation {writer} on {host} writes it since "
                 "{since}.{copied} To make this installation the writer, run `{command}`; the other one then stops "
                 "writing at its next write.")
READER_COPIED = (" This data directory is a copy of that installation's, or was moved, so it got an identity of its own "
                 "and does not write as the original.")

MESSAGES = {
    NEEDS_UPGRADE: ("Baza danych Cairnmind ma wersję schematu {version} i wymaga uaktualnienia do {current}; uruchom "
                    "`cairnmind init`, które najpierw zapisuje kopię zapasową."),
    INCOMPATIBLE: ("Wersja schematu bazy danych jest niezgodna: baza ma wersję {version!r}, a to wydanie czyta "
                   "wersję {current}."),
    SCHEMA_TOO_NEW: ("Magazyn SQLite ma wersję schematu {found}, a to wydanie czyta wersję {current}; otwórz go "
                     "wydaniem, które go zapisało. Nic nie zostało zmienione."),
    READER_REASON: ("Ta instalacja tylko czyta ten magazyn: instalacja {writer} na {host} zapisuje go od {since}."
                    "{copied} Aby ta instalacja stała się zapisującą, uruchom `{command}`; tamta przestanie wtedy "
                    "zapisywać przy swoim następnym zapisie."),
    READER_COPIED: (" Ten katalog danych jest kopią katalogu tamtej instalacji albo został przeniesiony, więc dostał "
                    "własną tożsamość i nie zapisuje jako oryginał."),
}
