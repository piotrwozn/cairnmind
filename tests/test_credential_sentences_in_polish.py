"""The sentences about the database password, its file and the address it is used with exist in English and Polish with
the same facts, paths, settings and commands (#593).

Every refusal is raised by the real code, where the credential tests (test_database_credentials.py,
test_engine_and_db_creds_edges.py, test_connect_only.py) already raise it. The English text, the logs and every JSON stay
as they were: each English sentence is compared with the text it had before, word for word.
"""
import json
import re
from dataclasses import replace

import httpx
import pytest
from conftest import make_symlink_or_skip, make_world_readable
from said_both import both
from test_cli_messages import entry
from test_database_credentials import (
    SECRET,
    STORED,
    config,
    doctor_block,
    mounted_secret,
    private_file,
    remote,
)

from cairnmind.cli_cmds import topology
from cairnmind.config import Settings
from cairnmind.storage import credential_messages, database_credentials, database_mode
from cairnmind.storage.arcade import ArcadeClient, ArcadeError
from cairnmind.storage.said import Said
from cairnmind.terminal import setup_profiles, terminal_i18n
from cairnmind.terminal.terminal_i18n import CATALOG, tr_said

ADMIN = "Admin-secret-1234567"
HELP = "set CAIRNMIND_ARCADE_PASSWORD, or name a private file (mode 0600) with arcade_password_file in config.json"
# Words of English that a Polish sentence of this catalog never contains (setting names and commands are not words).
ENGLISH_WORDS = {"the", "must", "which", "with", "not", "and", "only", "for", "from", "is", "are", "this", "that",
                 "needs", "set", "name", "file"}


@pytest.fixture(autouse=True)
def no_database_environment(monkeypatch):
    for prefix in ("CAIRNMIND_", "DEVBRAIN_"):
        for name in ("ARCADE_URL", "ARCADE_USER", "ARCADE_PASSWORD", "ARCADE_DATABASE", "ARCADE_DB_PREFIX",
                     "ARCADE_PASSWORD_FILE", "ARCADE_CA_FILE", "ARCADE_CONNECT_URL", "SESSION_ID"):
            monkeypatch.delenv(prefix + name, raising=False)


@pytest.fixture
def language(monkeypatch):
    def choose(value):
        monkeypatch.setattr(terminal_i18n, "language_for", lambda settings: value)
    return choose


def in_polish_only(polish):
    """No English fragment is left inside a Polish sentence (the words, not the setting names and commands)."""
    prose = re.sub(r"`[^`]*`|\{\w+\}|\S*[/\\]\S*|\b[A-Za-z_]+(?:\.[a-z]+|_[A-Za-z_]+)\b|[A-Z_]{4,}", " ", polish)
    assert not set(re.findall(r"[a-z]+", prose.lower())) & ENGLISH_WORDS, polish


def never_a_secret(*texts):
    for text in texts:
        assert not any(secret in text for secret in (SECRET, STORED, ADMIN)), text


# --- The catalog --------------------------------------------------------------------------------------------------

def test_every_sentence_has_a_polish_form_and_no_english_in_it():
    sentences = {value for name, value in vars(credential_messages).items()
                 if name.isupper() and name != "MESSAGES" and isinstance(value, str)}
    assert sentences == set(credential_messages.MESSAGES)
    for english, polish in credential_messages.MESSAGES.items():
        assert CATALOG[english] == polish and polish != english
        in_polish_only(polish)
    # the join of two missing settings is the key Said.join makes
    assert Said.joined(" and ", ["a", "b"]).template == credential_messages.JOIN_AND


# --- A password file ----------------------------------------------------------------------------------------------

def refused_file(tmp_path, named) -> ValueError:
    root = config(tmp_path / "data", arcade_url="https://db.example.org", arcade_user="cairnmind",
                  arcade_password_file=str(named))
    settings = Settings.load(root, create=True)
    with pytest.raises(ValueError, match="arcade_password_file") as refused:
        ArcadeClient(settings)
    return refused.value


def test_a_password_file_that_is_missing_relative_or_not_one_line_is_refused_in_both_languages(tmp_path):
    absent = tmp_path / "absent"
    english, polish = both(refused_file(tmp_path, absent), "arcade_password_file", absent)
    assert english == f"arcade_password_file names {absent}, which does not exist." and "nie istnieje" in polish
    in_polish_only(polish)

    english, polish = both(refused_file(tmp_path, "db-password"), "arcade_password_file")
    assert english == "arcade_password_file must be an absolute path." and "ścieżką bezwzględną" in polish

    target = private_file(tmp_path / "db-password", "\n")
    english, polish = both(refused_file(tmp_path, target), "arcade_password_file", target)
    assert english == (f"arcade_password_file names {target}, which must hold one line of printable characters "
                       "without spaces.") and "jeden wiersz" in polish
    never_a_secret(english, polish)

    folder = tmp_path / "a-folder"
    folder.mkdir(mode=0o700)
    english, polish = both(refused_file(tmp_path, folder), folder)
    # on Windows the folder has a sentence of its own, on POSIX it fails the same check as a file others can read
    assert english.startswith(f"arcade_password_file names {folder}, which must be a regular file of this user")
    assert "zwykłym plikiem" in polish or "zwykły plik" in polish
    english, polish = both(Said(credential_messages.FILE_IS_FOLDER, setting="arcade_password_file", path="/a/folder"),
                           "arcade_password_file", "/a/folder")
    assert english == "arcade_password_file names /a/folder, which must be a regular file of this user."
    assert polish == "arcade_password_file wskazuje /a/folder, a to musi być zwykły plik tego użytkownika."


def test_a_password_file_that_others_can_read_names_the_mode_and_the_limit(tmp_path):
    target = private_file(tmp_path / "db-password", SECRET)
    make_world_readable(target)
    english, polish = both(refused_file(tmp_path, target), target, "0600", "chmod 600", database_credentials.FILE_LIMIT)
    assert english == (f"arcade_password_file names {target}, which must be a regular file of this user with mode 0600 "
                       f"(chmod 600) and at most {database_credentials.FILE_LIMIT} bytes.")
    assert "trybem 0600" in polish
    never_a_secret(english, polish)


def test_a_link_names_the_rule_in_both_languages(tmp_path):
    target = private_file(tmp_path / "db-password", SECRET)
    link = tmp_path / "link"
    make_symlink_or_skip(link, target)
    english, polish = both(refused_file(tmp_path, link), link, "..data/NAME")
    assert english == (f"arcade_password_file names {link}, a symbolic link: a link is followed only as Kubernetes "
                       "mounts a secret: NAME -> ..data/NAME, and ..data -> a folder beside it whose name starts with "
                       "..; no other link is followed.")
    assert "dowiązanie symboliczne" in polish and "Kubernetes" in polish
    in_polish_only(polish)
    never_a_secret(english, polish)


def test_a_mounted_secret_that_others_can_read_is_refused_in_both_languages(tmp_path):
    named = mounted_secret(tmp_path / "secret", mode=0o440)
    english, polish = both(refused_file(tmp_path, named), named, "defaultMode 0400", database_credentials.FILE_LIMIT)
    assert "group and others cannot read" in english and "grupy i pozostałych" in polish
    in_polish_only(polish)


def test_a_stored_password_that_is_not_text_is_refused_in_both_languages():
    problem = database_credentials.resolve_password({"arcade_password": 123}, environ={})[2]
    english, polish = both(problem, "arcade_password", "config.json")
    assert english == "arcade_password in config.json must be text." and "musi być tekstem" in polish


# --- The address and the rules for another host --------------------------------------------------------------------

def test_the_rules_for_an_address_are_said_in_both_languages(tmp_path):
    base = remote(tmp_path)
    english, polish = both(database_credentials.problem(replace(base, arcade_url="http://[::1:bad")), "arcade_url")
    assert english == "arcade_url is not a valid address." and "nie jest poprawnym adresem" in polish
    english, polish = both(database_credentials.problem(replace(base, arcade_url="ftp://db.example.org")), "arcade_url")
    assert english == "arcade_url must start with https:// (or http:// for this machine)." and "musi zaczynać" in polish
    english, polish = both(database_credentials.problem(replace(base, arcade_url="https://db.example.org/?q=1")),
                           "arcade_url", "arcade_user", "CAIRNMIND_ARCADE_PASSWORD", "arcade_password_file", "0600")
    assert english == ("arcade_url must not carry a user, a password, a query or a fragment: the user is arcade_user and "
                       f"the password comes from outside the address ({HELP}).")
    in_polish_only(polish)
    english, _ = both(database_credentials.problem(replace(base, arcade_connect_url="ftp://x", arcade_url="ftp://x")),
                      "arcade_connect_url")
    assert english.startswith("arcade_connect_url must start with")
    english, polish = both(database_credentials.problem(replace(base, arcade_url="http://db.example.org:2480")),
                           "db.example.org", "127.0.0.1", "localhost", "::1")
    assert english == ("ArcadeDB on db.example.org, a host other than this machine, must be reached with https://; plain "
                       "http:// is allowed only for 127.0.0.1, localhost and ::1.") and "https://" in polish
    in_polish_only(polish)
    english, polish = both(database_credentials.problem(replace(base, arcade_user="1bad")), "arcade_user")
    assert english == "arcade_user must be a user name of letters, digits, _ and -, starting with a letter."
    assert "nazwą użytkownika" in polish


def test_a_remote_host_that_needs_a_password_says_the_help_in_each_language(tmp_path):
    english, polish = both(database_credentials.problem(remote(tmp_path, arcade_password="")), "db.example.org",
                           "CAIRNMIND_ARCADE_PASSWORD", "arcade_password_file", "0600")
    assert english == f"ArcadeDB on db.example.org needs a password: {HELP}." and "wymaga hasła" in polish
    in_polish_only(polish)
    refused_stored = replace(remote(tmp_path, arcade_password=""), _origin={"password": "config_refused"})
    english, polish = both(database_credentials.problem(refused_stored), "config.json", "db.example.org")
    assert english == ("The password stored in config.json is used only for the engine on this machine, not for "
                       f"db.example.org: {HELP}.") and "tylko dla silnika na tym komputerze" in polish
    in_polish_only(polish)


def test_root_on_another_host_names_everything_the_command_lacks_in_both_languages(tmp_path):
    rule = ("ArcadeDB user root is refused for db.example.org, a host other than this machine. Create a user with rights "
            "on this database only (cairnmind db create-user) and set arcade_user.")
    english, polish = both(database_credentials.problem(remote(tmp_path, arcade_user="root")), "db.example.org",
                           "cairnmind db create-user")
    assert english == rule and "Użytkownik root" in polish
    lacking = replace(remote(tmp_path, arcade_user="root", arcade_password="", arcade_database="derived_name"),
                      _origin={"user": "default", "database": "derived"})
    english, polish = both(database_credentials.problem(lacking), "db.example.org", "arcade_database", "derived_name",
                           "CAIRNMIND_ARCADE_USER", "CAIRNMIND_ARCADE_DATABASE")
    assert english == (f"{rule} ArcadeDB on db.example.org needs a password: {HELP}. Not set either, or left at the "
                       "default: arcade_database (the name derived_name, derived from this data directory's path, would "
                       "be used). Set them in config.json, or as CAIRNMIND_ARCADE_USER and CAIRNMIND_ARCADE_DATABASE, "
                       "to the user and the database created for this installation.")
    assert "wymaga hasła" in polish and "wyprowadzona ze ścieżki" in polish and "Nie ustawiono też" in polish
    in_polish_only(polish)


def test_a_connect_only_installation_without_the_password_says_what_it_lacks_in_both_languages(tmp_path):
    address = "http://127.0.0.1:2490"
    settings = Settings(data_dir=tmp_path, arcade_url=address, arcade_connect_url=address, arcade_password="",
                        arcade_database="derived_name", _origin={"user": "default", "database": "derived"})
    english, polish = both(database_credentials.problem(settings), address, "CAIRNMIND_ARCADE_PASSWORD", "arcade_user",
                           "root", "arcade_database", "derived_name")
    assert english == (f"ArcadeDB at {address}, which this installation only connects to, needs the password set where "
                       f"that server runs: {HELP}. Not set either, or left at the default: arcade_user (root, the "
                       "default, would be used) and arcade_database (the name derived_name, derived from this data "
                       "directory's path, would be used). Set them in config.json, or as CAIRNMIND_ARCADE_USER and "
                       "CAIRNMIND_ARCADE_DATABASE, to the user and the database created for this installation.")
    assert "z którą ta instalacja tylko się łączy" in polish and " i arcade_database" in polish
    in_polish_only(polish)
    english, polish = both(database_credentials.problem(replace(settings, _origin={})), address)
    assert english.endswith("arcade_password_file in config.json.") and polish.endswith("w config.json.")


# --- doctor, the new user and the refused sign-in --------------------------------------------------------------------

def test_the_notes_of_doctor_are_said_in_both_languages_and_the_json_stays_english(tmp_path, monkeypatch):
    settings = Settings.load(config(tmp_path / "data", arcade_password=STORED), create=True)
    block = doctor_block(settings, monkeypatch, lambda request: httpx.Response(
        200, json={"version": settings.arcade_version, "serverName": "t", "result": [{"ok": 1}]}))
    (note,) = block["notes"]
    english, polish = both(note, "config.json", "CAIRNMIND_ARCADE_PASSWORD")
    assert english.startswith("The database password is stored in config.json.") and "Hasło bazy danych" in polish
    assert json.loads(json.dumps(block))["notes"] == [english]
    never_a_secret(english, polish, json.dumps(block))

    url = "https://db.example.org:2490"
    derived = Settings.load(config(tmp_path / "other", arcade_connect_url=url, arcade_user="cairnmind"), create=True)
    block = doctor_block(derived, monkeypatch, lambda request: pytest.fail("a refused setup sent a request"))
    english, polish = both(block["notes"][0], derived.arcade_database, "CAIRNMIND_ARCADE_DATABASE")
    assert english.startswith("The database name is derived from this data directory's path.") and "Nazwa bazy" in polish
    # the refusal the block carries is the sentence the client raised, with its Polish form
    english, polish = both(block["error"], "arcade_password_file")
    assert english == json.loads(json.dumps(block))["error"] and "wymaga hasła" in polish


def fake_server(monkeypatch, *, create_user=None):
    """A server that knows the user and refuses its sign-in; ``create_user`` answers the command that makes it."""
    class Fake:
        def __init__(self, settings, administrator=False):
            self.administrator = administrator

        def server_info(self):
            return {"version": Settings.__dataclass_fields__["arcade_version"].default}

        def server_command(self, command):
            if command.startswith("create user"):
                raise create_user or ArcadeError("exists", status_code=409)

        def database_exists(self):
            return True

        def query(self, sql):
            raise ArcadeError("refused", status_code=401)

        def close(self):
            pass

    monkeypatch.setattr("cairnmind.storage.arcade.ArcadeClient", Fake)


def new_user_settings(tmp_path, **values):
    return replace(remote(tmp_path, **{"arcade_password": SECRET, **values}), _origin={"password": "environment"})


def test_what_a_new_user_needs_is_said_in_both_languages(tmp_path):
    root = replace(remote(tmp_path), arcade_user="root")
    english, polish = both(pytest.raises(ValueError, database_credentials._new_user, root).value, "arcade_user")
    assert english == "Set arcade_user to the new user's name first (letters, digits, _ and -; not root)."
    assert "Najpierw ustaw arcade_user" in polish
    outside = replace(remote(tmp_path), _origin={"password": "config"})
    english, polish = both(pytest.raises(ValueError, database_credentials._new_user, outside).value,
                           "config.json", "CAIRNMIND_ARCADE_PASSWORD")
    assert english == f"The new user's password must come from outside config.json: {HELP}."
    assert "spoza config.json" in polish
    spaced = new_user_settings(tmp_path, arcade_password="two words")
    english, polish = both(pytest.raises(ValueError, database_credentials._new_user, spaced).value)
    assert english == "The new user's password must be one line of printable characters without spaces."
    in_polish_only(polish)
    assert "two words" not in english + polish


def test_a_user_that_exists_but_cannot_sign_in_is_said_in_both_languages(tmp_path, monkeypatch):
    fake_server(monkeypatch)
    with pytest.raises(ArcadeError) as refused:
        database_credentials.create_user(new_user_settings(tmp_path), ADMIN)
    english, polish = both(refused.value.args[0], "cairnmind", "remote_test", "CAIRNMIND_ARCADE_PASSWORD",
                           "`cairnmind db create-user`")
    assert english == ("The user cairnmind already exists, and it cannot use the database remote_test with the password "
                       "this installation reads. Each database gets its own user: set arcade_user to a new name and its "
                       f"password ({HELP}), then run `cairnmind db create-user` again. If this user was created for this "
                       "database with another password, set that password instead. Nothing was created.")
    assert refused.value.status_code == 401 and "już istnieje" in polish
    in_polish_only(polish)
    never_a_secret(english, polish)


def test_a_user_that_was_not_created_says_why_and_never_a_secret(tmp_path, monkeypatch):
    fake_server(monkeypatch, create_user=ArcadeError(f"echo {SECRET} {ADMIN}", status_code=500))
    with pytest.raises(ArcadeError) as refused:
        database_credentials.create_user(new_user_settings(tmp_path), ADMIN)
    english, polish = both(refused.value.args[0], "cairnmind", "[redacted]")
    assert english == "The user cairnmind was not created: echo [redacted] [redacted]"
    assert polish == "Użytkownik cairnmind nie został utworzony: echo [redacted] [redacted]"
    # a refusal of ours inside it keeps its own Polish form
    monkeypatch.setattr("cairnmind.storage.database_mode.version_problem",
                        lambda settings, info: Said(credential_messages.USER_NAME_INVALID))
    with pytest.raises(ArcadeError) as ours:
        database_credentials.create_user(new_user_settings(tmp_path), ADMIN)
    english, polish = both(ours.value.args[0])
    assert "was not created: arcade_user must be a user name" in english
    assert "nie został utworzony: arcade_user musi być nazwą użytkownika" in polish
    in_polish_only(polish)


def test_a_refused_sign_in_of_a_connect_only_installation_names_the_way_out_in_both_languages(tmp_path):
    url = "https://db.example.org:2490"
    settings = remote(tmp_path, arcade_connect_url=url, arcade_url=url, arcade_user="cairnmind")
    english, polish = both(database_mode.sign_in_refused(settings), url, "cairnmind", "arcade_user",
                           "`cairnmind db create-user --admin-password-file FILE`")
    assert english.startswith(f". ArcadeDB at {url} did not accept the user cairnmind. If the database and this user")
    assert english.endswith("if this worked before, wait and try again.") and "30 sekund" in polish
    in_polish_only(polish)


def test_the_error_of_a_server_that_refused_the_sign_in_keeps_its_english_text_and_has_a_polish_form(tmp_path, monkeypatch):
    url = "https://db.example.org:2490"
    client = ArcadeClient(remote(tmp_path, arcade_connect_url=url, arcade_url=url, arcade_user="cairnmind"))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request",
                        lambda self, request: httpx.Response(401, json={"error": "bad password " + SECRET}))
    with pytest.raises(ArcadeError) as refused:
        client.query("SELECT 1 AS ok")
    english, polish = both(refused.value.args[0], url, "cairnmind", "ArcadeDB HTTP 401: bad password [redacted]")
    assert english.startswith("ArcadeDB HTTP 401: bad password [redacted]. ArcadeDB at ") and "nie przyjęła" in polish
    never_a_secret(english, polish)


# --- What the commands and screens show ------------------------------------------------------------------------------

@pytest.mark.parametrize("chosen", ["en", "pl"])
def test_the_command_says_a_password_file_refusal_in_the_chosen_language(tmp_path, monkeypatch, capsys, language, chosen):
    absent = tmp_path / "absent-admin-password"
    english, polish = both(pytest.raises(ValueError, database_credentials.admin_password, str(absent)).value,
                           "--admin-password-file", absent)
    language(chosen)
    code, shown = entry(monkeypatch, capsys, "--data-dir", str(tmp_path / "data"), "db", "create-user",
                        "--admin-password-file", str(absent))
    assert code == 1
    assert " ".join((polish if chosen == "pl" else english).split()) in " ".join(shown.err.split()), shown.err


def test_the_status_lines_say_the_problem_in_the_language_asked_for_and_the_json_stays_english(tmp_path):
    url = "https://db.example.org:2490"
    settings = replace(remote(tmp_path, arcade_connect_url=url, arcade_url=url, arcade_password=""),
                       _origin={"password": "none"})
    place = topology.topology(settings)
    english, polish = both(place["storage"]["problem"], "db.example.org", "CAIRNMIND_ARCADE_PASSWORD")
    assert english in place["lines"][0] and place["lines"][0] == topology.lines(place, "en")[0]
    assert polish in topology.lines(place, "pl")[0] and english not in topology.lines(place, "pl")[0]
    # what `status` and `doctor --json` print
    assert json.loads(json.dumps(place))["storage"]["problem"] == english


def test_the_setup_dialog_shows_the_refusal_of_a_password_file_in_its_own_language(tmp_path):
    settings = Settings.load(tmp_path / "data", create=True)
    absent = tmp_path / "absent"
    request = setup_profiles.Request("remote-db", url="https://db.example.org", user="cairnmind", database="cairnmind",
                                     password_file=str(absent))
    with pytest.raises(setup_profiles.SetupRefused) as refused:
        setup_profiles.remote_storage(settings, request)
    shown = {code: setup_profiles.render_one((refused.value.template, refused.value.values), code) for code in ("en", "pl")}
    assert f"arcade_password_file names {absent}, which does not exist." in shown["en"]
    assert f"arcade_password_file wskazuje {absent}, który nie istnieje." in shown["pl"]
    assert "does not exist" not in shown["pl"]

    # the administrator's file is refused the same way
    good = replace(request, password_file=str(private_file(tmp_path / "db-password", SECRET)))
    candidate = setup_profiles.remote_storage(settings, good)[1]
    with pytest.raises(setup_profiles.SetupRefused) as admin:
        setup_profiles._test_storage({"candidate": candidate}, replace(good, admin_password_file=str(absent)), False, {})
    assert "nie istnieje" in setup_profiles.render_one((admin.value.template, admin.value.values), "pl")
    never_a_secret(*shown.values())


def test_the_sign_in_advice_of_the_setup_dialog_is_said_in_both_languages(tmp_path):
    url = "https://db.example.org:2490"
    advice = database_mode.sign_in_refused(remote(tmp_path, arcade_connect_url=url, arcade_url=url, arcade_user="cairnmind"))
    english, polish = (setup_profiles.render_one((setup_profiles.SIGN_IN_REFUSED, {"advice": advice}), code)
                       for code in ("en", "pl"))
    assert "did not accept the user cairnmind" in english and "nie przyjęła użytkownika cairnmind" in polish
    assert "did not accept" not in polish


def test_the_setup_dialog_says_the_sign_in_advice_in_its_language_when_the_first_request_is_refused(tmp_path, monkeypatch):
    settings = Settings.load(tmp_path / "data", create=True)
    request = setup_profiles.Request("remote-db", url="https://db.example.org:2490", user="cairnmind",
                                     database="cairnmind", password_file=str(private_file(tmp_path / "db-password", SECRET)))
    candidate = setup_profiles.remote_storage(settings, request)[1]
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, req: httpx.Response(401, text="Unauthorized"))
    with pytest.raises(setup_profiles.SetupRefused) as refused:
        setup_profiles._test_storage({"candidate": candidate}, request, False, {"done": [], "tests": []})
    shown = {code: setup_profiles.render_one((refused.value.template, refused.value.values), code) for code in ("en", "pl")}
    assert "did not accept the user cairnmind" in shown["en"] and "nie przyjęła użytkownika cairnmind" in shown["pl"]
    assert "did not accept" not in shown["pl"] and "wait and try again" not in shown["pl"]
    never_a_secret(*shown.values())


def test_a_server_that_echoes_the_admin_password_as_its_version_never_shows_it(tmp_path, monkeypatch):
    class Echo:
        def __init__(self, settings, administrator=False):
            self.password = settings.arcade_password

        def server_info(self):
            return {"version": self.password}

        def close(self):
            pass

    monkeypatch.setattr("cairnmind.storage.arcade.ArcadeClient", Echo)
    settings = new_user_settings(tmp_path)
    for call in (database_credentials.plan_user, database_credentials.create_user):
        with pytest.raises(ArcadeError) as refused:
            call(settings, ADMIN)
        assert "runs version [redacted]" in str(refused.value)
        never_a_secret(str(refused.value), tr_said(Said.of(refused.value), "pl"))


def test_the_database_that_does_not_exist_and_the_certificate_file_are_said_in_both_languages(tmp_path):
    url = "https://db.example.org:2490"
    settings = remote(tmp_path, arcade_connect_url=url, arcade_url=url, arcade_user="cairnmind")
    english, polish = both(database_mode.missing_database(settings), "remote_test", url, "cairnmind",
                           "`cairnmind db create-user --admin-password-file FILE`")
    assert english.startswith(f"The database remote_test does not exist on ArcadeDB at {url}, or the user cairnmind has no "
                              "rights on it, and a connect-only installation creates none.")
    assert "nie ma do niej uprawnień" in polish and "no rights" not in polish
    in_polish_only(polish)
    relative = pytest.raises(ValueError, database_credentials.tls_context, replace(settings, arcade_ca_file="ca.pem")).value
    english, polish = both(relative, "arcade_ca_file")
    assert english == "arcade_ca_file must be an absolute path." and "bezwzględną" in polish
    absent = tmp_path / "ca.pem"
    unloadable = pytest.raises(ValueError, database_credentials.tls_context, replace(settings, arcade_ca_file=str(absent))).value
    english, polish = both(unloadable, "arcade_ca_file", absent)
    assert english.endswith("which cannot be loaded as PEM certificates.") and "nie można wczytać" in polish


def test_an_exception_that_was_not_raised_with_a_sentence_of_the_catalog_gives_its_text_as_it_was():
    assert Said.of(ValueError("plain words")) == "plain words"
    assert not isinstance(Said.of(ValueError("plain words")), Said)
    assert Said.of(ValueError(Said(credential_messages.NEW_USER_NAME))).template == credential_messages.NEW_USER_NAME
    assert tr_said(Said.of(ValueError("plain words")), "pl") == "plain words"
