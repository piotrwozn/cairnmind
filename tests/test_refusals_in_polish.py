"""The sentences of a refused or finished storage migration, and of a store of another schema version, exist in English
and Polish with the same facts and the same commands (#579).

Every refusal is raised by the real code (the migration itself, a store opened over a database of another version);
only the migration's long copy is not run here: the ArcadeDB-side refusals are checked where the existing tests drive
them (test_migration_everything.py, test_phase5_migrate_e2e.py, test_store_readonly.py).
"""
import ast
import json
import socket
import sqlite3
import string
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import own_module, plain_words
from said_both import COMMANDS, both
from test_cli_messages import entry, second_installation
from test_sqlite_schema_upgrade import frozen_database, settings_for
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.config import sqlite_db_path
from cairnmind.pal.file_locks import lock_exclusive
from cairnmind.storage import (
    connect_messages,
    credential_messages,
    database_mode,
    migration,
    migration_messages,
    schema_messages,
)
from cairnmind.storage.said import Said
from cairnmind.storage.sqlite_schema import SQLITE_SCHEMA_VERSION, SchemaTooNew
from cairnmind.storage.store_readonly import StoreNotReady
from cairnmind.storage.store_writer import Installation, lost_reason, reader_reason
from cairnmind.store import Store
from cairnmind.terminal import setup_profiles, terminal_i18n
from cairnmind.terminal.terminal_i18n import CATALOG, tr

runner = CliRunner()


@pytest.fixture(autouse=True)
def no_session(monkeypatch):
    for name in ("CAIRNMIND_SESSION_ID", "DEVBRAIN_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def language(monkeypatch):
    """The workspace's language setting, as a test sets it."""
    def choose(value):
        monkeypatch.setattr(terminal_i18n, "language_for", lambda settings: value)
    return choose


def sqlite_settings(base):
    base.mkdir(parents=True, exist_ok=True)
    return settings_for(base)


def with_a_store(base):
    settings = sqlite_settings(base)
    Store(settings.data_dir, settings=settings).close()
    return settings


def refusal(code, call):
    with pytest.raises(migration.MigrationError) as raised:
        call()
    assert raised.value.code == code
    return raised.value


def leave_a_state(settings, direction, **more):
    migration._atomic_write_json(migration.migration_state_path(settings.data_dir), {
        "migration_id": "abc123", "direction": direction, "status": "running", **more})


def closed_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# --- The catalog --------------------------------------------------------------------------------------------------

def field_names(text):
    return sorted(name for _, name, _, _ in string.Formatter().parse(text) if name)


@pytest.mark.parametrize("module", [migration_messages, schema_messages, credential_messages, connect_messages])
def test_every_sentence_has_a_polish_form_with_the_same_values_and_commands(module):
    sentences = {value for name, value in vars(module).items()
                 if name.isupper() and name != "MESSAGES" and isinstance(value, str)}
    assert sentences == set(module.MESSAGES)
    for english, polish in module.MESSAGES.items():
        assert field_names(polish) == field_names(english), english
        assert polish != english and CATALOG[english] == polish
        assert sorted(COMMANDS.findall(polish)) == sorted(COMMANDS.findall(english)), english


def test_no_refusal_of_the_migration_is_an_english_only_text():
    tree = ast.parse(Path(migration.__file__).read_text(encoding="utf-8"))
    raised = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
              and getattr(node.func, "id", "") in {"MigrationRefused", "MigrationParityError"}]
    assert len(raised) >= 20
    for call in raised:
        first = call.args[0]
        # the engine's own version problem (storage/database_mode.py) is the one text that is not ours to say
        assert (isinstance(first, ast.Call) and first.func.id == "Said") or getattr(first, "id", "") == "problem", call.lineno


# --- The refusals before the copy ---------------------------------------------------------------------------------

def test_the_refusals_before_the_copy_say_the_same_in_both_languages(tmp_path, monkeypatch):
    settings = with_a_store(tmp_path / "one")
    monkeypatch.setenv("CAIRNMIND_SESSION_ID", "session-1")
    english, polish = both(refusal("in_session", lambda: migration.migrate(settings, to="server")), "cairnmind migrate")
    assert "sesji" in polish and "coding session" in english
    both(refusal("in_session", lambda: migration.abort_migration(settings)), "--abort")
    monkeypatch.delenv("CAIRNMIND_SESSION_ID")

    both(refusal("invalid_batch_size", lambda: migration.migrate(settings, to="server", batch_size=0)), "batch_size")
    both(refusal("no_migration_state", lambda: migration.abort_migration(settings)))
    both(refusal("no_migration_state", lambda: migration.migrate(settings, resume=True)))
    both(refusal("invalid_target", lambda: migration.migrate(settings, to="nonsense")), "--to server", "--to sqlite")
    both(refusal("already_on_target", lambda: migration.migrate(settings, to="sqlite")), "SQLite")
    both(refusal("already_on_target", lambda: migration.migrate(replace(settings, storage_backend="arcade"), to="server")),
         "ArcadeDB")
    both(refusal("invalid_namespace", lambda: migration.migrate(settings, to="server", target_namespace="bad name!")),
         "'bad name!'")

    leave_a_state(settings, "sqlite_to_arcade")
    both(refusal("migration_pending", lambda: migration.migrate(settings, to="server")),
         "abc123", "`cairnmind migrate --resume`", "`cairnmind migrate --abort`")
    with (settings.data_dir / migration.MIGRATION_LOCK_FILE).open("a", encoding="utf-8") as held:
        lock_exclusive(held, blocking=False)
        both(refusal("lock_held", lambda: migration.abort_migration(settings)), "migration.lock")
    migration.migration_state_path(settings.data_dir).unlink()

    with (settings.data_dir / migration.MIGRATION_LOCK_FILE).open("a", encoding="utf-8") as held:
        lock_exclusive(held, blocking=False)
        both(refusal("lock_held", lambda: migration.migrate(settings, to="server")), "migration.lock")


def test_a_source_that_is_missing_and_a_disk_that_is_full_name_their_values(tmp_path):
    empty = sqlite_settings(tmp_path / "empty")
    both(refusal("source_missing", lambda: migration.migrate(empty, to="server")), sqlite_db_path(empty))

    settings = with_a_store(tmp_path / "full")
    full = refusal("insufficient_disk_space",
                   lambda: migration.migrate(settings, to="server", disk_usage_fn=lambda path: SimpleNamespace(free=1)))
    required = full.args[0].values["required"]
    assert required >= migration.MIN_FREE_DISK_BYTES
    english, polish = both(full, settings.data_dir, 1, required)
    assert "miejsca" in polish and "free disk space" in english


def test_a_target_server_that_does_not_answer_is_named_with_its_address(tmp_path):
    settings = with_a_store(tmp_path)
    url = f"http://127.0.0.1:{closed_port()}"
    unreachable = replace(settings, arcade_url=url, arcade_connect_url=url)
    english, polish = both(refusal("target_unreachable", lambda: migration.migrate(unreachable, to="server")), url)
    assert "nieosiągalny" in polish and "unreachable" in english


def test_an_old_sqlite_file_another_process_holds_says_what_to_do_in_both_languages(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    sqlite3.connect(db).close()

    def held(source, target):
        exc = PermissionError(13, "The file cannot be moved", None, 32)
        exc.winerror = 32  # the argument is ignored off Windows
        raise exc

    own_module(monkeypatch, migration, "os", replace=held)
    english, polish = both(refusal("source_in_use", lambda: migration._archive_sqlite_file(db)),
                           "state.db", "`cairnmind migrate --resume`")
    assert "jest nadal otwarty" in polish and "still open in another process" in english


def test_an_abort_after_the_cutover_names_the_resume_in_both_languages(tmp_path):
    settings = with_a_store(tmp_path)
    leave_a_state(settings, "arcade_to_sqlite", target_db_path=str(sqlite_db_path(settings)))
    both(refusal("cutover_done", lambda: migration.abort_migration(settings)), "`cairnmind migrate --resume`")
    assert Path(sqlite_db_path(settings)).is_file()


# --- What the command prints --------------------------------------------------------------------------------------

@pytest.mark.parametrize("chosen", ["en", "pl"])
def test_the_command_says_a_refusal_in_the_chosen_language(tmp_path, language, chosen):
    settings = with_a_store(tmp_path)
    english, polish = both(refusal("already_on_target", lambda: migration.migrate(settings, to="sqlite")))
    language(chosen)
    result = runner.invoke(cli.app, ["--data-dir", str(settings.data_dir), "migrate", "--to", "sqlite"])
    assert result.exit_code == 2 and result.output.startswith("Error: ")
    assert " ".join((polish if chosen == "pl" else english).split()) in " ".join(result.output.split())


@pytest.mark.parametrize("chosen", ["en", "pl"])
def test_the_usage_errors_of_the_command_are_in_the_chosen_language(tmp_path, language, chosen):
    settings = with_a_store(tmp_path)
    language(chosen)
    for arguments, sentence in ((["--abort", "--resume"], migration_messages.USE_ABORT_ALONE),
                                (["--resume", "--to", "sqlite"], migration_messages.USE_RESUME_WITHOUT_TO),
                                ([], migration_messages.SPECIFY_WHAT_TO_DO)):
        result = runner.invoke(cli.app, ["--data-dir", str(settings.data_dir), "migrate", *arguments])
        assert result.exit_code == 2 and " ".join(tr(sentence, chosen).split()) in plain_words(result.output), result.output


@pytest.mark.parametrize("chosen", ["en", "pl"])
def test_an_abort_says_what_it_left_untouched_and_json_stays_as_it_was(tmp_path, monkeypatch, language, chosen):
    settings = with_a_store(tmp_path)
    settings.storage_backend = "arcade"  # the cutover has not happened: the target is the partial SQLite file
    settings.save()
    leave_a_state(settings, "arcade_to_sqlite", target_db_path=str(tmp_path / "partial.db"))
    language(chosen)
    monkeypatch.setattr(cli, "_stdout_is_terminal", lambda: True)
    result = runner.invoke(cli.app, ["--data-dir", str(settings.data_dir), "migrate", "--abort"])
    assert result.exit_code == 0
    assert result.output.strip() == tr(migration_messages.ABORTED, chosen, migration_id="abc123")

    leave_a_state(settings, "arcade_to_sqlite", target_db_path=str(tmp_path / "partial.db"))
    monkeypatch.setattr(cli, "_stdout_is_terminal", lambda: False)
    shown = json.loads(runner.invoke(cli.app, ["--data-dir", str(settings.data_dir), "migrate", "--abort"]).output)
    assert shown == {"aborted": True, "migration_id": "abc123", "direction": "arcade_to_sqlite",
                     "cleaned_target": True, "config_unchanged": True}


@pytest.mark.parametrize("chosen", ["en", "pl"])
def test_the_summary_of_a_finished_migration_has_every_value_in_both_languages(tmp_path, monkeypatch, language, chosen):
    settings = with_a_store(tmp_path)
    done = {"migrated": True, "total_rows": 1234, "collections": 28, "source_backend": "arcade", "target_backend": "sqlite",
            "sha256": "0123456789abcdef" * 4, "archived_sqlite": str(tmp_path / "state.db.migrated-x.bak"),
            "person_confirmations": "claims_of_the_migration", "confirmations_turned_into_claims": 3}
    monkeypatch.setattr(migration, "migrate", lambda *args, **kwargs: done)  # the copy itself is tested elsewhere
    language(chosen)
    monkeypatch.setattr(cli, "_stdout_is_terminal", lambda: True)
    lines = runner.invoke(cli.app, ["--data-dir", str(settings.data_dir), "migrate", "--to", "sqlite"]).output.splitlines()
    assert len(lines) == 3
    assert lines[0] == tr(migration_messages.MIGRATED, chosen, rows=1234, collections=28, source="arcade", target="sqlite",
                          sha="0123456789abcdef")
    assert str(tmp_path / "state.db.migrated-x.bak") in lines[1] and lines[1] == tr(
        migration_messages.ARCHIVED, chosen, path=done["archived_sqlite"])
    assert lines[2] == tr(migration_messages.SOURCE_WAS_READ_ONLY, chosen, count=3)
    if chosen == "pl":
        assert "wiersze: 1234" in lines[0] and "Zarchiwizowano" in lines[1] and "3" in lines[2]
    monkeypatch.setattr(cli, "_stdout_is_terminal", lambda: False)
    assert json.loads(runner.invoke(cli.app, ["--data-dir", str(settings.data_dir), "migrate", "--to", "sqlite"]).output) == done


# --- A store of another schema version, and a reader ---------------------------------------------------------------

def test_an_older_store_names_the_upgrade_in_both_languages_and_the_command_says_it_in_polish(tmp_path, monkeypatch, capsys, language):
    settings = settings_for(tmp_path)
    frozen_database(Path(sqlite_db_path(settings)), 4)
    with pytest.raises(StoreNotReady) as older:
        Store.open_readonly(settings)
    english, polish = both(older.value, 4, SQLITE_SCHEMA_VERSION, "`cairnmind init`")
    assert f"schema version 4 and needs the upgrade to {SQLITE_SCHEMA_VERSION}" in english and "wersję schematu 4" in polish
    for chosen, expected in (("en", english), ("pl", polish)):
        language(chosen)
        code, shown = entry(monkeypatch, capsys, "--data-dir", str(settings.data_dir), "project", "list")
        assert code == 1 and " ".join(expected.split()) in " ".join(shown.err.split()), shown.err


def test_a_newer_store_is_refused_in_both_languages_by_the_writer_and_the_reader(tmp_path):
    settings = with_a_store(tmp_path)
    db = Path(sqlite_db_path(settings))
    ahead = SQLITE_SCHEMA_VERSION + 1
    conn = sqlite3.connect(str(db), isolation_level=None)
    conn.execute(f"PRAGMA user_version = {ahead}")
    conn.close()
    with pytest.raises(SchemaTooNew) as writer:
        Store(settings.data_dir, settings=settings)
    english, polish = both(writer.value, ahead, SQLITE_SCHEMA_VERSION)
    assert "this release reads version" in english and "to wydanie czyta wersję" in polish
    with pytest.raises(StoreNotReady) as reader:
        Store.open_readonly(settings)
    assert both(reader.value, ahead, SQLITE_SCHEMA_VERSION) == (english, polish)


def test_a_version_this_release_does_not_read_is_incompatible_in_both_languages(tmp_path):
    settings = settings_for(tmp_path)
    frozen_database(Path(sqlite_db_path(settings)), SQLITE_SCHEMA_VERSION, schema=5)
    with sqlite3.connect(str(sqlite_db_path(settings))) as conn:
        conn.execute("UPDATE devbrain_meta SET doc = ? WHERE name = 'schema_version'",
                     (json.dumps({"name": "schema_version", "value": 99}),))
    with pytest.raises(StoreNotReady) as refused:
        Store.open_readonly(settings)
    english, polish = both(refused.value, 99, SQLITE_SCHEMA_VERSION)
    assert "is incompatible" in english and "niezgodna" in polish


def test_a_reader_installation_says_who_writes_and_how_to_take_over_in_both_languages(tmp_path):
    first_settings = sqlite_settings(tmp_path / "first")
    first = Store(first_settings.data_dir, settings=first_settings)
    reader = Store(second_installation(tmp_path, first))
    assert reader.read_only
    english, polish = both(reader.not_writer, "cairnmind store takeover --yes")
    assert english.startswith("This installation only reads this store") and polish.startswith("Ta instalacja tylko czyta")

    row = {"installation_id": "a" * 32, "host": "elsewhere", "since": "2026-11-01T00:00:00Z"}
    copy_english, copy_polish = both(reader_reason(Installation("b" * 32, copied_from="a" * 32), row), "elsewhere")
    assert "is a copy of that installation's" in copy_english and "jest kopią" in copy_polish
    assert "is a copy" not in both(reader_reason(Installation("b" * 32), row))[0]
    reader.close()
    first.close()


def test_a_write_on_a_reader_says_its_notice_once_in_polish_and_once_in_english(tmp_path, monkeypatch, capsys, language):
    first_settings = sqlite_settings(tmp_path / "first")
    first = Store(first_settings.data_dir, settings=first_settings)
    data_dir = second_installation(tmp_path, first)
    for chosen, start in (("pl", "Cairnmind: Ta instalacja tylko czyta"), ("en", "Cairnmind: This installation only reads")):
        language(chosen)
        code, shown = entry(monkeypatch, capsys, "--data-dir", str(data_dir), "remember", "demo", "a note")
        lines = [line for line in shown.err.splitlines() if line.strip()]
        # The unknown project is a second, later refusal: the notice itself is said once, in one language.
        assert code == 1 and lines[0].startswith(start), shown.err
        assert sum("takeover --yes" in line for line in lines) == 1, shown.err
    first.close()


def test_the_release_and_takeover_sentences_are_said_in_both_languages():
    settings = SimpleNamespace(arcade_version="26.1.1", arcade_url="http://127.0.0.1:2480", arcade_connect_url="")
    english, polish = both(database_mode.version_problem(settings, {"version": "1.0"}), "26.1.1")
    assert "does not match the pinned" in english and "nie zgadza się" in polish
    settings.arcade_connect_url = "http://example.invalid:2480"
    english, polish = both(database_mode.version_problem(settings, {"version": "1.0"}), "1.0", "26.1.1")
    assert "does not support" in english and "nie obsługuje" in polish
    english, polish = both(lost_reason({"installation_id": "a" * 32, "host": "elsewhere", "since": "2026-11-01"}),
                           "aaaaaaaa", "elsewhere", "2026-11-01", "cairnmind store takeover --yes")
    assert "took over writing" in english and "przejęła zapisywanie" in polish


def test_the_setup_dialog_shows_a_schema_refusal_in_its_own_language(tmp_path, monkeypatch):
    settings = settings_for(tmp_path)
    frozen_database(Path(sqlite_db_path(settings)), 4)
    with pytest.raises(setup_profiles.SetupRefused) as refused:
        setup_profiles._test_readable(settings, {"tests": []})
    english, polish = (setup_profiles.render_one((refused.value.template, refused.value.values), code)
                       for code in ("en", "pl"))
    assert "needs the upgrade" in english and "wymaga uaktualnienia" in polish and "needs the upgrade" not in polish


def test_a_reader_that_meets_an_older_store_is_told_both_things_in_both_languages(tmp_path):
    settings = settings_for(tmp_path)
    db = Path(sqlite_db_path(settings))
    frozen_database(db, 4)
    writer = {"name": "writer", "installation_id": "another-installation", "host": "elsewhere",
              "since": "2026-11-01T00:00:00Z", "history": []}
    with sqlite3.connect(str(db)) as conn:
        conn.execute("INSERT INTO devbrain_meta(name, doc) VALUES ('writer', ?)", (json.dumps(writer),))
    with pytest.raises(StoreNotReady) as refused:
        Store(settings.data_dir, settings=settings)
    english, polish = both(refused.value, "elsewhere", "cairnmind store takeover --yes", "`cairnmind init`")
    assert f"needs the upgrade to {SQLITE_SCHEMA_VERSION}" in english and "This installation only reads" in english
    assert f"wymaga uaktualnienia do {SQLITE_SCHEMA_VERSION}" in polish and "Ta instalacja tylko czyta" in polish


def test_a_sentence_that_is_not_kept_with_its_key_is_shown_as_it_is(monkeypatch):
    monkeypatch.setattr(terminal_i18n, "language_for", lambda settings: "pl")
    plain = StoreNotReady("The database engine is not running.")
    assert cli._io.said(plain, SimpleNamespace(data_dir=Path("."))) == "The database engine is not running."
    assert isinstance(Said("x {y}", y=1), str) and Said("x {y}", y=1) == "x 1"
