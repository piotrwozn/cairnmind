"""Polish localization for `cairnmind doctor` summaries and structured `Said` topology messages over `/status` (#596)."""
from __future__ import annotations

import io
import json
import string

import pytest
from said_both import COMMANDS
from test_first_start_summary import healthy as doctor_healthy
from test_topology import REMOTE, clean_environment, make, remote_store  # noqa: F401 - autouse fixture
from typer.testing import CliRunner

from cairnmind import cli
from cairnmind.cli_cmds import doctor_attention, first_start
from cairnmind.cli_cmds.topology import lines as topology_lines
from cairnmind.cli_cmds.topology import topology
from cairnmind.config import Settings
from cairnmind.memory import integrations
from cairnmind.pal import platform_hints
from cairnmind.storage import database_credentials, engine_docker, graph_duplicates, store_writer
from cairnmind.storage.said import Said
from cairnmind.storage.store_writer import Installation, lost_reason, reader_reason
from cairnmind.terminal import cockpit_state, terminal_setup
from cairnmind.terminal.terminal_i18n import CATALOG, tr_said

runner = CliRunner()


def _placeholders(text: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(text) if name}


def test_doctor_attention_catalog_completeness_and_placeholders():
    names = {
        name
        for name, value in vars(doctor_attention).items()
        if name.isupper() and isinstance(value, str) and not name.startswith("_")
    }
    sentences = {getattr(doctor_attention, name) for name in names}
    imported = set(first_start.MESSAGES) | set(engine_docker.MESSAGES) | set(graph_duplicates.MESSAGES)
    local_sentences = sentences - imported
    assert local_sentences == set(doctor_attention.MESSAGES)
    for english in sentences:
        assert english in CATALOG, english
    for english in local_sentences:
        polish = doctor_attention.MESSAGES[english]
        assert polish != english, english
        assert _placeholders(polish) == _placeholders(english), english
        assert sorted(COMMANDS.findall(polish)) == sorted(COMMANDS.findall(english)), english
        assert CATALOG[english] == polish


def test_said_wire_round_trip_for_real_nested_storage_messages(tmp_path):
    no_pw = make(tmp_path / "remote", arcade_connect_url="https://db.example:2490")
    cred_problem = database_credentials.problem(no_pw)
    assert isinstance(cred_problem, Said)

    invalid_engine = make(tmp_path / "engine", engine_mode="dokker")
    place_engine = topology(invalid_engine)
    assert place_engine["storage"].get("said") and "engine_problem" in place_engine["storage"]["said"]

    row = {"installation_id": "11112222333344445555666677778888", "host": "db-host", "since": "2026-12-01T10:00:00Z"}
    me = Installation("aaaa2222333344445555666677778888", copied_from=row["installation_id"])
    r_reason = reader_reason(me, row)
    l_reason = lost_reason(row)

    for original in (cred_problem, r_reason, l_reason):
        raw_wire = json.loads(json.dumps(original.to_wire()))
        rebuilt = Said.from_wire(raw_wire)
        assert rebuilt is not None
        assert str(rebuilt) == str(original)
        assert tr_said(rebuilt, "pl") == tr_said(original, "pl")
        assert tr_said(rebuilt, "pl") != str(original)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "text",
        [],
        {"template": "ok"},
        {"template": "ok", "values": {}, "extra": 1},
        {"template": 123, "values": {}},
        {"template": "ok", "values": []},
        {"template": "{x.__class__}", "values": {"x": "a"}},
        {"template": "{x[0]}", "values": {"x": "a"}},
        {"template": "{x!r}", "values": {"x": "a"}},
        {"template": "{x:>1000}", "values": {"x": "a"}},
        {"template": "{}", "values": {"x": "a"}},
        {"template": "{missing}", "values": {}},
        {"template": "{x}", "values": {"not-ident": "a", "x": "a"}},
        {"template": "{x}", "values": {"x": ["list"]}},
        {"template": "{bad", "values": {}},
    ],
)
def test_said_from_wire_rejects_malformed_or_unsafe_payloads(payload):
    assert Said.from_wire(payload) is None


def test_said_from_wire_rejects_excessive_nesting_and_untrusted_template():
    nested: dict = {"template": "leaf", "values": {}}
    for _ in range(10):
        nested = {"template": "{p0}", "values": {"p0": nested}}
    assert Said.from_wire(nested) is None

    unlisted = Said.from_wire({"template": "Untrusted {name} template", "values": {"name": "foo"}})
    assert unlisted is not None
    assert tr_said(unlisted, "pl") == "Untrusted foo template"


def test_topology_omits_said_when_healthy_and_ignores_mismatched_said(tmp_path):
    healthy = topology(make(tmp_path), writer={"role": "writer"})
    assert "said" not in healthy["storage"]
    assert "said" not in healthy["storage"]["writer"]
    assert "said" not in healthy["models"]
    (tmp_path / "conn").mkdir()
    assert "said" not in topology(remote_store(tmp_path / "conn"), writer={"role": "writer"})["storage"]

    bad_remote = topology(make(tmp_path / "r", arcade_connect_url="https://db.example:2490"))
    tampered = json.loads(json.dumps(bad_remote))
    tampered["storage"]["problem"] = "Plain external error message."
    lines = topology_lines(tampered, "pl")
    assert "Plain external error message." in lines[0]


def test_setup_screen_renders_polish_storage_engine_and_writer_over_json(tmp_path):
    row = {"installation_id": "11112222333344445555666677778888", "host": "team-db", "since": "2026-12-01T10:00:00Z"}
    me = Installation("aaaa2222333344445555666677778888", copied_from=row["installation_id"])

    cases = [
        (
            make(tmp_path / "cred_user", arcade_connect_url="https://db.example:2490", arcade_user="cairnmind",
                 arcade_password=""),
            {"role": "writer"},
            ["ArcadeDB na db.example wymaga hasła", "CAIRNMIND_ARCADE_PASSWORD"],
            ["needs a password"],
        ),
        (
            make(tmp_path / "cred_root", arcade_connect_url="https://db.example:2490"),
            {"role": "writer"},
            ["Użytkownik root ArcadeDB jest odrzucany", "Hasło zapisane w config.json"],
            ["User root is refused", "password stored in config.json"],
        ),
        (
            make(tmp_path / "eng", engine_mode="dokker"),
            {"role": "writer"},
            ["engine_mode w config.json ma wartość 'dokker'"],
            ["engine_mode in config.json is"],
        ),
        (
            make(tmp_path / "reader", knowledge_agent="disabled"),
            {"role": "reader", "reason": reader_reason(me, row)},
            ["Ta instalacja tylko czyta ten magazyn: instalacja 11112222 na team-db zapisuje go od 2026-12-01T10:00:00Z",
             "został przeniesiony"],
            ["writes it since", "copied or moved"],
        ),
        (
            make(tmp_path / "lost"),
            {"role": "lost", "reason": lost_reason(row)},
            ["Instalacja 11112222 na team-db przejęła zapisywanie tego magazynu o 2026-12-01T10:00:00Z"],
            ["writes to the store since"],
        ),
        (
            make(tmp_path / "kagent", knowledge_agent="maybe"),
            {"role": "writer"},
            ["knowledge_agent w config.json ma wartość 'maybe'; musi to być enabled albo disabled."],
            ["knowledge_agent in config.json is"],
        ),
    ]
    for settings, writer, expected_pl, forbidden_en in cases:
        status = json.loads(json.dumps({"topology": topology(settings, writer=writer), "writer": writer}))
        rendered = terminal_setup.describe(status, "pl")
        for expected in expected_pl:
            assert expected in rendered
        for forbidden in forbidden_en:
            assert forbidden not in rendered

    remote = make(tmp_path / "remote_models", memory_chat=REMOTE, memory_embedding=REMOTE)
    remote_status = json.loads(json.dumps({"topology": topology(remote, writer={"role": "writer"})}))
    rendered_remote = terminal_setup.describe(remote_status, "pl")
    assert "Modele pamięci: czat" in rendered_remote and "innym komputerze" in rendered_remote


def test_doctor_summary_in_polish_across_healthy_and_fault_states(monkeypatch, tmp_path):
    monkeypatch.setattr(platform_hints, "host_system", lambda *a, **k: "linux")
    healthy = doctor_healthy(
        topology=topology(make(tmp_path, knowledge_agent="disabled"), writer={"role": "writer"}),
        gpu={"chip": "Apple M4", "memory_gib": 32},
    )
    pl_lines = doctor_attention.summary(healthy, language="pl")
    joined = "\n".join(pl_lines)
    assert "Pamięć jest przechowywana w " in joined
    assert "Baza: ArcadeDB na tym komputerze" in joined
    assert "Ten Mac: Apple M4, 32 GiB pamięci zunifikowanej, współdzielonej z modelami." in pl_lines
    assert "Wymagane i obecne:" in pl_lines
    assert "Wymagane i brakujące: nic." in pl_lines
    assert "Opcjonalne i wyłączone:" in pl_lines
    assert "Zainstaluj tmux >= 3.4 w Ubuntu: sudo apt install tmux" in joined
    assert "Zainstaluj codex w tej samej dystrybucji WSL co Cairnmind." in joined
    assert "Pełny raport: cairnmind doctor --json" in pl_lines
    for english_heading in ("Required and present:", "Required and missing:", "Optional and off:", "Full report:"):
        assert english_heading not in pl_lines

    broken = doctor_healthy(
        java={"on_path": False, "compatible": False},
        arcadedb={"mode": "managed", "engine": "native", "available": False, "url": "http://x:1", "error": "ConnectError"},
        docker={"available": False, "error": "docker was not found on PATH."},
        knowledge_agent="",
        ollama={"available": False, "url": "http://127.0.0.1:11434"},
        clients={"codex": {"installed": True, "verified_resume": False}},
        pulse={"status": "drift", "drift_files": ["a.py"], "stale_test_tasks": [], "degraded_entities": []},
        mcp_presets=[{"client": "cursor", "configured": True, "path": "/repo/.cursor/mcp.json"}],
        mcp_handshake={"ok": False, "error": "timeout"},
        security_guards={"read_before_write_ack": True, "snapshot_profile": "strict"},
    )
    del broken["knowledge_agent"]
    broken_pl = "\n".join(doctor_attention.summary(broken, language="pl"))
    assert "Wymagane i brakujące:" in broken_pl
    assert "Silnik wymaga Javy 21 lub nowszej" in broken_pl
    assert "Docker nie odpowiada, a silnik działa w Dockerze: Nie znaleziono polecenia docker w PATH." in broken_pl
    assert "Opcjonalne i niedziałające:" in broken_pl
    assert "Ollama nie odpowiada; lokalne modele wymagają `ollama serve`." in broken_pl
    assert "codex jest zainstalowany, ale testy jego kontraktu nie przechodzą; zobacz cairnmind doctor --contract." in broken_pl
    assert "Kontrole wstępne:" in broken_pl
    assert "1 rozbieżności, 0 nieaktualnych testów, 0 zdegradowanych" in broken_pl
    assert "Klienci MCP: cursor" in broken_pl
    assert "Uzgodnienie MCP: BŁĄD (timeout)" in broken_pl
    assert "Ochrona bezpieczeństwa: ACK odczytu przed zapisem ON, profil migawki=strict" in broken_pl


def test_doctor_cli_uses_workspace_language_for_human_summary_and_keeps_json_unchanged(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    settings.knowledge_agent = "disabled"
    settings.save()
    cockpit_state.CockpitState(settings).update({"language": "pl"})

    monkeypatch.setattr(integrations, "doctor", lambda s: {
        **doctor_healthy(data_dir=str(s.data_dir), knowledge_agent=first_start.KNOWLEDGE_DISABLED),
    })
    monkeypatch.setattr(store_writer, "inspect", lambda s: {"role": "writer"})
    monkeypatch.setattr(cli, "service_alive", lambda s: False)
    monkeypatch.setattr(cli, "store_for_read", lambda s: (_ for _ in ()).throw(RuntimeError("offline")))

    monkeypatch.setattr(cli, "_stdout_is_terminal", lambda: True)
    human_pl = runner.invoke(cli.app, ["--data-dir", str(data_dir), "doctor"])
    assert human_pl.exit_code == 0, human_pl.output
    assert "Pamięć jest przechowywana w " in human_pl.output
    assert "Wymagane i obecne:" in human_pl.output
    assert "Required and present:" not in human_pl.output

    json_pl = runner.invoke(cli.app, ["--data-dir", str(data_dir), "doctor", "--json"])
    assert json_pl.exit_code == 0, json_pl.output
    report_pl = json.loads(json_pl.output)

    cockpit_state.CockpitState(settings).update({"language": "en"})
    json_en = runner.invoke(cli.app, ["--data-dir", str(data_dir), "doctor", "--json"])
    assert json_en.exit_code == 0, json_en.output
    report_en = json.loads(json_en.output)
    assert report_pl == report_en


def test_doctor_attention_main_pipe_supports_flag_and_data_dir_language(tmp_path, monkeypatch, capsys):
    data_dir = tmp_path / "data"
    settings = Settings.load(data_dir, create=True)
    cockpit_state.CockpitState(settings).update({"language": "pl"})

    report = doctor_healthy(
        data_dir=str(data_dir),
        topology=json.loads(json.dumps(topology(settings, writer={"role": "writer"}))),
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(report)))
    assert doctor_attention.main([]) == 0
    out_auto = capsys.readouterr().out
    assert "Pamięć jest przechowywana w " in out_auto
    assert "Wymagane i obecne:" in out_auto

    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    assert doctor_attention.main(["--language", "pl"]) == 0
    out_unreadable = capsys.readouterr().out
    assert "Nie udało się odczytać raportu doctor." in out_unreadable
    assert "Pełny raport: cairnmind doctor --json" in out_unreadable
