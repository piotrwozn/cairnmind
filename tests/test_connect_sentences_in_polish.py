"""The sentences of an installation that only connects to a database server exist in English and Polish with the same
facts, addresses, settings and commands (#595).

Every sentence is raised by the real code, where the connect-only tests (test_connect_only.py) already raise it. The
English text, the logs and every JSON stay as they were: each English sentence is compared with the text it had before,
word for word.
"""
import io
import json
import re
from pathlib import Path

import pytest
import typer
from conftest import plain_words
from said_both import both
from test_cli_messages import entry
from test_credential_sentences_in_polish import in_polish_only
from test_database_credentials import config

from cairnmind.cli_cmds import cli_entry, topology
from cairnmind.cli_cmds import io as cli_io
from cairnmind.config import Settings
from cairnmind.storage import connect_messages, database_credentials, database_mode, engine
from cairnmind.storage.arcade import ArcadeClient, ArcadeError
from cairnmind.storage.said import Said
from cairnmind.storage.store_readonly import StoreNotReady
from cairnmind.store import Store
from cairnmind.terminal import setup_profiles, terminal_i18n
from cairnmind.terminal.terminal_i18n import CATALOG

SECRET = "Some-password-1234"
URL = "https://db.example.org:2490"
GUIDE = "docs/DEPLOYMENT.md"
STATUS = "`cairnmind engine status`"
ROOT = Path(__file__).resolve().parents[1]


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


def connect_settings(tmp_path, url=URL, **values) -> Settings:
    return Settings(data_dir=tmp_path, arcade_url=url, arcade_connect_url=url, arcade_user="cairnmind",
                    arcade_password=SECRET, arcade_database="remote_test", **values)


def nothing_listens() -> str:
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


# --- The catalog --------------------------------------------------------------------------------------------------

def test_every_sentence_has_a_polish_form_and_no_english_in_it():
    sentences = {value for name, value in vars(connect_messages).items()
                 if name.isupper() and name != "MESSAGES" and isinstance(value, str)}
    assert sentences == set(connect_messages.MESSAGES)
    for english, polish in connect_messages.MESSAGES.items():
        assert CATALOG[english] == polish and polish != english
        in_polish_only(polish)


def test_every_action_an_engine_refusal_names_is_in_the_catalog():
    named = set()
    for path in (ROOT / "src" / "cairnmind").rglob("*.py"):
        named |= set(re.findall(r'\brefusal\(settings, "([^"]+)"\)', path.read_text(encoding="utf-8")))
    assert {"install an engine", "start an engine", "stop an engine"} <= named <= set(connect_messages.MESSAGES)


# --- Why, the refusal and the server that does not answer ----------------------------------------------------------

def test_what_puts_an_installation_in_connect_only_mode_is_said_in_both_languages(tmp_path):
    english, polish = both(database_mode.why(connect_settings(tmp_path)), "arcade_connect_url")
    assert english == "arcade_connect_url names that address" and polish == "wskazuje go arcade_connect_url"
    elsewhere = Settings(data_dir=tmp_path, arcade_url=URL)
    english, polish = both(database_mode.why(elsewhere))
    assert english == "that address is not on this machine" and "nie jest na tym komputerze" in polish
    https_here = Settings(data_dir=tmp_path, arcade_url="https://127.0.0.1:2490")
    english, polish = both(database_mode.why(https_here), "https")
    assert english == "that address is https, which the engine Cairnmind manages never serves"
    in_polish_only(polish)
    # the JSON that `engine status` and `doctor` print keeps the English sentence
    assert json.loads(json.dumps(database_mode.describe(https_here)))["reason"] == english


@pytest.mark.parametrize("call, verb, polish_verb", [
    (lambda settings: engine.install_engine(settings), "install", "nie instaluje silnika"),
    (lambda settings: engine.start_command(settings), "start", "nie uruchamia silnika"),
    (lambda settings: engine.stop_engine(settings), "stop", "nie zatrzymuje silnika"),
])
def test_the_refusal_of_an_engine_command_is_said_in_both_languages(tmp_path, call, verb, polish_verb):
    with pytest.raises(engine.ConnectOnly) as refused:
        call(connect_settings(tmp_path))
    english, polish = both(refused.value, URL, GUIDE, STATUS, "arcade_connect_url")
    assert english == (f"This installation only connects to ArcadeDB at {URL} (arcade_connect_url names that address); "
                       f"it does not {verb} an engine. The server is installed, started and stopped where it runs "
                       f"(see {GUIDE}). {STATUS} shows whether it answers and which version it runs.")
    assert polish_verb in polish and "Ta instalacja tylko się łączy" in polish
    in_polish_only(polish)


def test_a_server_that_does_not_answer_is_said_in_both_languages(tmp_path):
    url = nothing_listens()
    settings = connect_settings(tmp_path, url)
    with pytest.raises(ArcadeError) as refused:
        ArcadeClient(settings).server_info()
    english, polish = both(refused.value, url, "ConnectError", "arcade_connect_url")
    assert english == (f"ArcadeDB at {url} is unavailable (ConnectError). This installation only connects to it "
                       "(arcade_connect_url names that address) and starts no engine of its own: start the server "
                       "where it runs, or check the address, the network and a port-forward or tunnel in between.")
    assert f"ArcadeDB pod adresem {url} jest niedostępna (ConnectError)." in polish
    in_polish_only(polish)
    english, polish = both(database_mode.unavailable(settings), url)
    assert english.startswith(f"ArcadeDB at {url} is unavailable. This") and "niedostępna. Ta instalacja" in polish


def test_a_reader_that_cannot_reach_the_server_says_it_in_both_languages(tmp_path, monkeypatch):
    url = nothing_listens()
    monkeypatch.setenv("CAIRNMIND_ARCADE_PASSWORD", SECRET)
    settings = Settings.load(config(tmp_path / "data", arcade_connect_url=url, arcade_user="cairnmind"), create=True)
    with pytest.raises(StoreNotReady) as refused:
        Store.open_readonly(settings)
    english, polish = both(refused.value, url, "arcade_connect_url")
    assert english.startswith(f"ArcadeDB at {url} is unavailable") and "starts no engine of its own" in english
    assert "jest niedostępna" in polish and "nie uruchamia własnego silnika" in polish
    never_the_password(english, polish)


def never_the_password(*texts):
    assert not any(SECRET in text for text in texts), texts


def test_an_address_that_is_not_valid_is_said_in_both_languages():
    english, polish = both(database_mode.shown("ftp://user@db.example.org"))
    assert english == "an address that is not valid" and polish == "adres, który nie jest poprawny"
    assert database_mode.shown(URL) == URL


# --- What is said once when the mode is saved ---------------------------------------------------------------------

def test_the_note_of_the_saved_mode_is_said_in_both_languages_and_never_written_to_a_file(tmp_path, monkeypatch):
    url = "http://127.0.0.1:2999"
    data = config(tmp_path / "data")
    monkeypatch.setenv("CAIRNMIND_ARCADE_CONNECT_URL", url)
    settings = Settings.load(data, create=True)
    assert settings._origin["connect_saved"] is True
    path = data / "config.json"
    english, polish = both(database_mode.saved_note(settings), url, path, "arcade_connect_url")
    assert english == (f"Saved arcade_connect_url = {url} in {path}: this data directory is connect-only from now on, "
                       "also for a command started without the variable. To go back to the engine Cairnmind manages, "
                       "remove arcade_connect_url from that file and unset the variable.")
    assert polish.startswith(f"Zapisano arcade_connect_url = {url} w {path}: ten katalog danych od teraz tylko się łączy")
    in_polish_only(polish)
    # the note is printed, never stored: config.json holds the address and no sentence, in any language
    stored = path.read_text(encoding="utf-8")
    assert json.loads(stored)["arcade_connect_url"] == url and "Saved" not in stored and "Zapisano" not in stored


# --- The conflicts of the connect address -------------------------------------------------------------------------

def test_the_conflicts_of_the_connect_address_are_said_in_both_languages(tmp_path, monkeypatch):
    settings = Settings.load(config(tmp_path / "one", arcade_connect_url=123))
    with pytest.raises(ValueError, match="arcade_connect_url must be an address") as refused:
        ArcadeClient(settings)
    english, polish = both(refused.value, "arcade_connect_url", "https://db.example:2490")
    assert english == "arcade_connect_url must be an address, such as https://db.example:2490."
    assert "musi być adresem" in polish
    in_polish_only(polish)

    monkeypatch.setenv("CAIRNMIND_ARCADE_CONNECT_URL", "http://127.0.0.1:2999")
    monkeypatch.setenv("CAIRNMIND_ARCADE_URL", "http://127.0.0.1:2480")
    settings = Settings.load(config(tmp_path / "two"))
    with pytest.raises(ValueError, match="name different database addresses") as refused:
        ArcadeClient(settings)
    english, polish = both(refused.value, "CAIRNMIND_ARCADE_URL", "arcade_connect_url", "CAIRNMIND_ARCADE_CONNECT_URL")
    assert english == ("CAIRNMIND_ARCADE_URL and arcade_connect_url (CAIRNMIND_ARCADE_CONNECT_URL) name different "
                       "database addresses; set only one of them.")
    assert "wskazują różne adresy" in polish
    in_polish_only(polish)
    # the status says the problem in the language asked for, and its JSON keeps the English sentence
    place = topology.topology(settings)
    assert polish in topology.lines(place, "pl")[0] and polish not in topology.lines(place, "en")[0]
    assert json.loads(json.dumps(place))["storage"]["problem"] == english


def test_a_wrong_engine_mode_is_said_in_both_languages(tmp_path):
    settings = Settings(data_dir=tmp_path, engine_mode="dokker")
    with pytest.raises(ValueError, match="engine_mode in config.json is 'dokker'") as refused:
        database_mode.engine_mode(settings)
    english, polish = both(refused.value, "engine_mode", "'dokker'", "native", "docker")
    assert english == "engine_mode in config.json is 'dokker'; it must be native or docker."
    in_polish_only(polish)
    place = topology.topology(settings)
    assert polish in topology.lines(place, "pl")[0] and english not in topology.lines(place, "pl")[0]
    assert json.loads(json.dumps(place))["storage"]["engine_problem"] == english


# --- What the commands and screens show ---------------------------------------------------------------------------

def connect_environment(monkeypatch, url):
    monkeypatch.setenv("CAIRNMIND_ARCADE_CONNECT_URL", url)
    monkeypatch.setenv("CAIRNMIND_ARCADE_USER", "cairnmind")
    monkeypatch.setenv("CAIRNMIND_ARCADE_PASSWORD", SECRET)


@pytest.mark.parametrize("chosen", ["en", "pl"])
def test_the_command_says_the_saved_mode_and_the_refusal_in_the_chosen_language(tmp_path, monkeypatch, capsys,
                                                                              language, chosen):
    url = nothing_listens()
    connect_environment(monkeypatch, url)
    data = config(tmp_path / "data")
    settings = Settings.load(data)
    refusal = database_mode.refusal(settings, "install an engine")
    saved = database_mode.saved_note(settings)
    language(chosen)
    code, shown = entry(monkeypatch, capsys, "--data-dir", str(data), "engine", "install")
    assert code == 2
    spoken = plain_words(shown.err)
    for sentence in (saved, refusal):
        assert plain_words(terminal_i18n.tr_said(sentence, chosen)) in spoken, shown.err
    if chosen == "pl":
        assert "Zapisano arcade_connect_url" in spoken and "nie instaluje silnika" in spoken
        assert "it does not" not in spoken and "Saved arcade_connect_url" not in spoken
    else:
        assert "it does not install an engine" in spoken and "Zapisano" not in spoken


@pytest.mark.parametrize("chosen", ["en", "pl"])
def test_the_hook_says_the_saved_mode_in_the_chosen_language(tmp_path, monkeypatch, capsys, language, chosen):
    url = nothing_listens()
    connect_environment(monkeypatch, url)
    data = config(tmp_path / "data")
    monkeypatch.setattr("cairnmind.memory.integrations.hook", lambda settings, payload, client: None)
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    language(chosen)
    cli_entry._run_hook(str(data), "claude")
    spoken = plain_words(capsys.readouterr().err)
    assert (f"Saved arcade_connect_url = {url}" in spoken) == (chosen == "en")
    assert (f"Zapisano arcade_connect_url = {url}" in spoken) == (chosen == "pl")


@pytest.mark.parametrize("chosen", ["en", "pl"])
def test_the_mcp_command_says_the_saved_mode_in_the_chosen_language(tmp_path, monkeypatch, capsys, language, chosen):
    url = nothing_listens()
    connect_environment(monkeypatch, url)
    data = config(tmp_path / "data")
    monkeypatch.setattr("cairnmind.mcp.mcp_server.run", lambda settings, **kwargs: None)
    language(chosen)
    _, shown = entry(monkeypatch, capsys, "--data-dir", str(data), "mcp")
    spoken = plain_words(shown.err)
    assert (f"Saved arcade_connect_url = {url}" in spoken) == (chosen == "en")
    assert (f"Zapisano arcade_connect_url = {url}" in spoken) == (chosen == "pl")


def test_the_certificate_refusal_of_a_connect_only_https_server_is_said_in_both_languages():
    english, polish = both(Said(connect_messages.CERTIFICATE_REFUSED, url=URL), URL, "arcade_ca_file")
    assert english == (f"The certificate of ArcadeDB at {URL} could not be verified; "
                       "name a private certificate authority with arcade_ca_file")
    assert polish.startswith("Nie udało się zweryfikować certyfikatu")
    in_polish_only(polish)


@pytest.mark.parametrize("chosen", ["en", "pl"])
def test_a_command_that_needs_the_engine_on_this_machine_says_why_in_the_chosen_language(tmp_path, capsys, language,
                                                                                         chosen):
    settings = connect_settings(tmp_path)
    language(chosen)
    with pytest.raises(typer.Exit) as refused:
        cli_io._managed_only(settings, "`cairnmind eval run`")
    assert refused.value.exit_code == 2
    spoken = plain_words(capsys.readouterr().err)
    if chosen == "en":
        assert spoken.startswith("Error: `cairnmind eval run` creates and drops temporary databases. This installation "
                                 f"only connects to ArcadeDB at {URL}")
        assert "it does not create or drop a database." in spoken and spoken.endswith(
            "Run it on an installation with the engine on this machine.")
    else:
        assert spoken.startswith("Error: `cairnmind eval run` tworzy i usuwa tymczasowe bazy. Ta instalacja tylko się łączy")
        assert "nie tworzy ani nie usuwa bazy." in spoken and spoken.endswith(
            "Uruchom to polecenie w instalacji z silnikiem na tym komputerze.")
        assert "it does not" not in spoken and "creates and drops" not in spoken
        in_polish_only(spoken.replace("`cairnmind eval run`", ""))


def test_the_setup_screen_says_a_server_that_does_not_answer_in_its_own_language(tmp_path, monkeypatch):
    url = nothing_listens()
    monkeypatch.setenv("CAIRNMIND_ARCADE_PASSWORD", SECRET)
    settings = Settings.load(config(tmp_path / "data", arcade_connect_url=url, arcade_user="cairnmind"), create=True)
    with pytest.raises(setup_profiles.SetupRefused) as refused:
        setup_profiles._test_readable(settings, {"tests": []})
    shown = {code: setup_profiles.render_one((refused.value.template, refused.value.values), code) for code in ("en", "pl")}
    assert f"ArcadeDB at {url} is unavailable (ConnectError). This installation only connects to it" in shown["en"]
    assert f"ArcadeDB pod adresem {url} jest niedostępna (ConnectError). Ta instalacja tylko się z nią łączy" in shown["pl"]
    assert "unavailable" not in shown["pl"] and "only connects" not in shown["pl"]
    never_the_password(*shown.values())


def test_the_json_of_the_connect_commands_keeps_the_english_sentences(tmp_path):
    settings = connect_settings(tmp_path, nothing_listens())
    status = engine.engine_status(settings)
    assert status["mode"] == "connect" and status["reason"] == "arcade_connect_url names that address"
    assert status["error"].startswith("ArcadeDB at ") and "starts no engine of its own" in status["error"]
    block = database_credentials.doctor_block(settings, timeout=1.5)
    # The same sentence from both; how the closed port answered (refused at once, or no answer in time, as on
    # Windows) is the one part that may differ between two attempts.
    how = re.compile(r"\((?:ConnectError|ConnectTimeout)\)")
    assert how.sub("()", json.loads(json.dumps(block))["error"]) == how.sub("()", status["error"])
    assert how.search(status["error"]) and how.search(block["error"])
    assert "niedostępna" not in json.dumps({**status, "block": block})
