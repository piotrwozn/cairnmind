"""Definitions of the names a question and its hits use, added to the initial evidence (issue #104)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_knowledge import FakeOllama, document, final, workspace  # noqa: F401  (workspace is a fixture)

from cairnmind.agents.agent import EXCERPT_CHARS, INITIAL_HITS, KnowledgeAgent
from cairnmind.scip.definitions import (
    MAX_DEFINITION_ATTEMPTS,
    MAX_DEFINITIONS,
    MAX_ROWS,
    candidate_names,
    definition_lines,
    find_definitions,
    rank_definitions,
)
from cairnmind.scip.ingest import index_project

CONFIG = '''"""Settings."""
from dataclasses import dataclass

TIMEOUT_SECONDS = 60


@dataclass
class Settings:
    data_dir: str = "data"
    host: str = "127.0.0.1"
    port: int = 5101
    cockpit_port: int = 5102
    workers: int = 4

    def url(self):
        return f"http://{self.host}:{self.port}"
'''
COCKPIT = '''import socket


def serve(settings, port=None):
    listener = socket.socket()
    # the cockpit listens where it is told, or on the configured cockpit port
    listener.bind(("127.0.0.1", port if port is not None else getattr(settings, "cockpit_port", 5102)))
    return listener
'''
TEST = '''TIMEOUT_SECONDS = 5
cockpit_port = 9999


def test_serve():
    assert serve(None, cockpit_port)
'''


def _project(workspace):  # noqa: F811
    store, project, settings = workspace
    root = Path(project["root"])
    (root / "pkg").mkdir()
    (root / "tests").mkdir()
    (root / "pkg" / "config.py").write_text(CONFIG)
    (root / "pkg" / "cockpit.py").write_text(COCKPIT)
    (root / "tests" / "test_cockpit.py").write_text(TEST)
    index_project(store, project["id"])
    return store, project, settings, root


def test_candidate_names_take_code_names_and_joined_question_terms():
    code, plain = candidate_names("What is the database schema version?",
                                  ['if version != SCHEMA_VERSION:\n    getattr(settings, "cockpit_port", 1)',
                                   "plain words only, self.retry_budget"])
    assert {"schema_version", "database_schema", "version", "VERSION"} <= set(plain)
    # Written as code in a hit: a code name, whatever its case, and so not also a word name.
    assert {"SCHEMA_VERSION", "cockpit_port", "retry_budget", "self.retry_budget"} <= set(code)
    assert not {"settings", "plain", "self"} & set(code) and "SCHEMA_VERSION" not in plain


def test_ranking_drops_unrelated_names_and_tests_that_a_primary_file_defines():
    rows = [{"symbol": {"name": "cockpit_port", "kind": "constant"}, "path": "tests/test_cockpit.py"},
            {"symbol": {"name": "Settings.cockpit_port", "kind": "field", "owner": "Settings", "member": "cockpit_port"},
             "path": "pkg/config.py"},
            {"symbol": {"name": "Settings.port", "kind": "field", "owner": "Settings", "member": "port"},
             "path": "pkg/config.py"},
            {"symbol": {"name": "serve", "kind": "function"}, "path": "pkg/cockpit.py"},
            {"symbol": {"name": "TIMEOUT_SECONDS", "kind": "constant"}, "path": "tests/test_cockpit.py"}]
    ranked = rank_definitions("On which port does the cockpit listen by default?", rows)
    # cockpit and port: both words; port alone. serve shares only its file name and TIMEOUT nothing:
    # both are dropped, and so is the test's cockpit_port, which the settings file defines.
    assert [(row["symbol"]["name"], row["path"]) for row in ranked] == [
        ("Settings.cockpit_port", "pkg/config.py"), ("Settings.port", "pkg/config.py")]
    only_test = rank_definitions("What is the cockpit port?", rows[:1])
    assert [row["path"] for row in only_test] == ["tests/test_cockpit.py"]  # no primary file defines it


def test_a_field_is_shown_with_the_fields_around_it_and_its_class_header():
    lines = CONFIG.split("\n")
    first, last = definition_lines(lines, 12, 12, EXCERPT_CHARS)
    shown = lines[first - 1:last]
    assert shown[0] == "class Settings:" and "    cockpit_port: int = 5102" in shown
    assert "    port: int = 5101" in shown and "    workers: int = 4" in shown
    assert "TIMEOUT_SECONDS = 60" not in shown  # the header ends the scope upwards
    first, last = definition_lines(lines, 12, 12, 60)
    assert "    cockpit_port: int = 5102" in lines[first - 1:last] and len("\n".join(lines[first - 1:last])) <= 60
    # A definition longer than the excerpt is shown from its first line.
    assert definition_lines(lines, 8, 17, 40) == (8, 8)


async def test_the_definition_of_a_used_setting_is_shown_and_citable(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    # Notes that match the question better than the settings file, so that the file is not
    # among the hits that are always kept and its definition is shown on its own.
    for index in range(INITIAL_HITS - MAX_DEFINITIONS):
        document(store, project, f"Cockpit port note {index}: the cockpit listens on the default cockpit port.",
                 uri=f"notes://cockpit-{index}")

    def answer(messages, tools):
        shown = json.loads(messages[1]["content"])["initial_evidence"]
        definition = next(item for item in shown if item.get("kind") == "definition"
                          and item["definition"] == "Settings.cockpit_port")
        return final(definition["source_id"], "    cockpit_port: int = 5102", "5102.")

    model = FakeOllama([answer])
    result = await KnowledgeAgent(store, settings, model).ask(project["id"], "On which port does the cockpit listen by default?")
    assert result["status"] == "complete" and result["answer"] == "5102."
    assert result["sources"][0]["uri"] == str(root / "pkg" / "config.py") and result["sources"][0]["line_start"] == 12
    shown = json.loads(model.calls[0]["messages"][1]["content"])["initial_evidence"]
    definitions = [item for item in shown if item.get("kind") == "definition"]
    assert 1 <= len(definitions) <= MAX_DEFINITIONS and len(shown) <= INITIAL_HITS
    entry = next(item for item in definitions if item["definition"] == "Settings.cockpit_port")
    lines = (root / "pkg" / "config.py").read_text().split("\n")
    assert entry["path"] == "pkg/config.py" and entry["definition_kind"] == "field"
    assert entry["text"] == "\n".join(lines[entry["line_start"] - 1:entry["line_end"]])
    # The test file assigns cockpit_port too, but a primary file defines it.
    assert all(not item["path"].startswith("tests/") for item in definitions)
    catalog = json.loads(model.calls[0]["messages"][1]["content"])["citation_catalog"]
    assert entry["source_id"] in {item["source_id"] for item in catalog}


async def test_definitions_are_shown_before_the_hits_and_lead_the_first_catalog(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    for index in range(INITIAL_HITS):
        document(store, project, f"Cockpit port note {index}: the cockpit listens on the default cockpit port.",
                 uri=f"notes://cockpit-{index}")
    model = FakeOllama([{"content": "not JSON"}, {"content": "still not JSON"}])
    await KnowledgeAgent(store, settings, model).ask(project["id"], "On which port does the cockpit listen by default?")
    prompt = json.loads(model.calls[0]["messages"][1]["content"])
    shown = prompt["initial_evidence"]
    kinds = [item.get("kind") == "definition" for item in shown]
    count = sum(kinds)
    # The line that states the value comes before the passages that mention it; the hits follow
    # in their order, the lowest-ranked ones having given their places.
    assert 1 <= count <= MAX_DEFINITIONS and len(shown) == INITIAL_HITS
    assert kinds == [True] * count + [False] * (INITIAL_HITS - count)
    assert shown[0]["definition"] == "Settings.cockpit_port"
    # The short catalog of the first call (a few entries) starts with them too.
    catalog = prompt["citation_catalog"]
    assert len(catalog) < INITIAL_HITS
    assert [item["source_id"] for item in catalog[:count]] == [item["source_id"] for item in shown[:count]]
    assert catalog[0]["quote_excerpt"] == shown[0]["text"][:600]


async def test_a_question_whose_names_resolve_to_nothing_is_asked_as_before(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    (root / "notes.md").write_text("Lunch is at noon in the small kitchen.\n")
    index_project(store, project["id"])
    model = FakeOllama([{"content": json.dumps({"answer": "unknown", "citations": [], "unknowns": ["none"]})}])
    await KnowledgeAgent(store, settings, model).ask(project["id"], "Where is lunch?")
    shown = json.loads(model.calls[0]["messages"][1]["content"])["initial_evidence"]
    assert shown and all(item.get("kind") != "definition" for item in shown)


@pytest.mark.parametrize("question, first", [
    ("What is SCHEMA_VERSION?", "SCHEMA_VERSION"),
    ("What is the default ask_timeout?", "Settings.ask_timeout"),
    ("What is the default Settings.port?", "Settings.port"),
])
def test_a_definition_the_question_names_as_code_ranks_first(question, first):
    rows = [{"symbol": {"name": name, "kind": kind, **({"owner": "Settings", "member": name.split(".")[1]}
                                                       if "." in name else {})}, "path": path}
            for name, kind, path in [("VERSION", "constant", "pkg/memory.py"),
                                     ("SCHEMA_VERSION", "constant", "pkg/store.py"),
                                     ("Settings.timeout", "field", "pkg/config.py"),
                                     ("Settings.ask_timeout", "field", "pkg/config.py"),
                                     ("Settings.port", "field", "pkg/config.py"),
                                     ("default_port", "function", "pkg/net.py")]]
    ranked = rank_definitions(question, rows)
    assert ranked and ranked[0]["symbol"]["name"] == first


def test_definitions_come_from_the_asked_worktree_only_and_in_a_stable_order(workspace, tmp_path):  # noqa: F811
    store, project, settings, root = _project(workspace)
    # Another registered root whose files sort before pkg/config.py (the sort is by label, then the relative path) and
    # define the same name more often than the bound on candidate rows: a bound applied before the worktree filter
    # would leave only these, and the main root would lose its definition.
    second = tmp_path / "a-second-worktree"
    (second / "pkg").mkdir(parents=True)
    (second / "pkg" / "a_config.py").write_text(CONFIG.replace("5102", "6102"))  # sorts before its own copies
    for index in range(MAX_ROWS + 10):
        (second / "pkg" / f"aaa_{index:03d}.py").write_text(f"class Settings:\n    cockpit_port: int = {index}\n")
    store.add_project_root(project["id"], second)
    index_project(store, project["id"])
    agent = KnowledgeAgent(store, settings, FakeOllama())
    hits = [{"source_id": "none", "text": 'getattr(settings, "cockpit_port", 1)'}]
    question = "On which port does the cockpit listen by default?"
    first = agent._definitions(project["id"], question, hits, {}, worktree=str(second))
    again = agent._definitions(project["id"], question, hits, {}, worktree=str(second))
    assert first and [item["text"] for item in first] == [item["text"] for item in again]
    assert all(item["uri"].startswith(str(second)) for item in first)
    assert any("6102" in item["text"] for item in first)
    main = agent._definitions(project["id"], question, hits, {})
    assert main and all(item["uri"].startswith(str(root)) for item in main)
    assert any("5102" in item["text"] for item in main)
    # the 200 rows of the other root, sorted first, must not take the place of this root's row of the field
    rows = find_definitions(store, agent.retriever, project["id"], question, [hits[0]["text"]])
    assert ("Settings.cockpit_port", "pkg/config.py") in [(row["symbol"]["name"], row["path"]) for row in rows]


def test_files_changed_since_indexing_cost_a_bounded_number_of_checks(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    for index in range(MAX_DEFINITION_ATTEMPTS + 4):
        (root / "pkg" / f"limits_{index}.py").write_text(f"RETRY_LIMIT = {index}\n")
    index_project(store, project["id"])
    for index in range(MAX_DEFINITION_ATTEMPTS + 4):  # every definition is stale now
        (root / "pkg" / f"limits_{index}.py").write_text(f"# moved\nRETRY_LIMIT = {index}\n")
    agent = KnowledgeAgent(store, settings, FakeOllama())
    checks, real = [], agent._source
    agent._source = lambda *args, **kwargs: checks.append(args[0]) or real(*args, **kwargs)
    counted, real_query = [], store.query
    store.query = lambda *args, **kwargs: counted.append(args[0]) or real_query(*args, **kwargs)
    try:
        found = agent._definitions(project["id"], "What is the retry limit?", [], {})
    finally:
        store.query, agent._source = real_query, real
    assert found == [] and len(checks) == MAX_DEFINITION_ATTEMPTS
    print(f"stale: checks={len(checks)} queries={len(counted)}")


def test_a_hit_and_a_definition_of_one_file_both_reach_the_repair_catalog(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    agent = KnowledgeAgent(store, settings, FakeOllama())
    source = store.find("sources", {"uri": str(root / "pkg" / "config.py"), "is_current": True}, columns=["id"])[0]["id"]
    lines = CONFIG.split("\n")
    evidence = {}
    hit = agent._hits([{"id": "chunk", "source_id": source, "text": "\n".join(lines[:4]), "line_start": 1,
                        "line_end": 4, "uri": str(root / "pkg" / "config.py")}], project["id"], evidence)
    definitions = agent._definitions(project["id"], "On which port does the cockpit listen by default?",
                                     [*hit, {"source_id": "none", "text": "cockpit_port"}], evidence)
    assert any(item["source_id"] == source for item in definitions)
    catalog = agent._citation_catalog(project["id"], evidence, "not JSON")
    passages = [item["quote_excerpt"] for item in catalog if item["source_id"] == source]
    assert hit[0]["text"] in passages
    assert any("cockpit_port: int = 5102" in passage for passage in passages) and len(passages) == 2


def test_a_function_the_question_names_in_snake_case_is_shown(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    (root / "pkg" / "jobs.py").write_text("def claim_job(worker, lease_seconds=60):\n    return worker, lease_seconds\n")
    index_project(store, project["id"])
    agent = KnowledgeAgent(store, settings, FakeOllama())
    found = agent._definitions(project["id"], "What does claim_job do by default?", [], {})
    assert found and found[0]["definition"] == "claim_job" and found[0]["definition_kind"] == "function"
    assert "lease_seconds=60" in found[0]["text"]


def test_a_named_definition_is_not_crowded_out_by_a_common_word(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    (root / "pkg" / "models.py").write_text("".join(
        f"class Model{index:03d}:\n    name: str = 'm{index}'\n\n\n" for index in range(MAX_ROWS + 10)))
    (root / "pkg" / "profiles.py").write_text("PROFILE_NAME = 'local'\n")
    index_project(store, project["id"])
    agent = KnowledgeAgent(store, settings, FakeOllama())
    found = agent._definitions(project["id"], "What is the default name in PROFILE_NAME?", [], {})
    assert found and found[0]["definition"] == "PROFILE_NAME"


def test_a_name_made_of_question_words_outranks_a_one_word_overlap():
    rows = [{"symbol": {"name": "SUPPORT_TOKENS", "kind": "constant"}, "path": "pkg/support.py"},
            {"symbol": {"name": "Settings.answer_tokens", "kind": "field", "owner": "Settings",
                        "member": "answer_tokens"}, "path": "pkg/config.py"},
            {"symbol": {"name": "MAX_LISTED", "kind": "constant"}, "path": "pkg/summary.py"}]
    ranked = rank_definitions("How many tokens may an answer have by default?", rows)
    assert [row["symbol"]["name"] for row in ranked] == ["Settings.answer_tokens", "SUPPORT_TOKENS"]
    # Two shared words and a file named after the question do not outrank a name made only of
    # question words.
    longer = {"symbol": {"name": "SUPPORT_ANSWER_TOKENS_LIMIT", "kind": "constant"}, "path": "pkg/answers.py"}
    ranked = rank_definitions("How many tokens may an answer have by default?", [longer, *rows])
    assert [row["symbol"]["name"] for row in ranked][:2] == ["Settings.answer_tokens", "SUPPORT_ANSWER_TOKENS_LIMIT"]
    # Filler words (max) are left out and words compare by stem: listed is list.
    ranked = rank_definitions("How many entries does a summary list at most?", rows)
    assert [row["symbol"]["name"] for row in ranked] == ["MAX_LISTED"]


def test_a_one_word_name_is_never_a_full_match():
    from cairnmind.scip.definitions import relevance
    question = "What is the default delay of a retry, in seconds?"
    field = {"name": "RequestBody.retry", "kind": "field", "owner": "RequestBody", "member": "retry"}
    assert relevance(question, field, "pkg/service.py") == (0, 0, 1, 0)
    assert relevance("How many tokens may an answer have?", {"name": "ANSWER_TOKENS"}, "pkg/a.py")[1] == 1


def test_a_name_that_is_only_a_filler_word_is_not_a_match():
    """A constant called DEFAULT says nothing about what a question on "the default delay" asks:
    it must not take the place of the setting among the few definitions shown."""
    from cairnmind.scip.definitions import relevance
    question = "What is the default delay of a retry, in seconds?"
    rows = [{"symbol": {"name": "DEFAULT", "kind": "constant"}, "path": "pkg/carrier.py"},
            {"symbol": {"name": "Options.send_delay", "kind": "field", "owner": "Options", "member": "send_delay"},
             "path": "pkg/options.py"},
            {"symbol": {"name": "MAX", "kind": "constant"}, "path": "pkg/limits.py"}]
    assert [row["symbol"]["name"] for row in rank_definitions(question, rows)] == ["Options.send_delay"]
    assert relevance(question, rows[0]["symbol"], rows[0]["path"])[2] == 0
    # Written as code it is still found, and beside a question word a filler word counts as before.
    assert rank_definitions("What does `DEFAULT` hold in carrier.py?", rows[:1])
    assert relevance(question, {"name": "DEFAULT_DELAY", "kind": "constant"}, "pkg/a.py")[1:3] == (0, 2)


def test_of_two_one_word_matches_the_one_whose_file_shares_a_word_ranks_first():
    rows = [{"symbol": {"name": "TIMEOUT", "kind": "constant"}, "path": "pkg/billing.py"},
            {"symbol": {"name": "TIMEOUT", "kind": "constant"}, "path": "pkg/journal.py"}]
    ranked = rank_definitions("What is the journal timeout?", rows)
    assert [row["path"] for row in ranked] == ["pkg/journal.py", "pkg/billing.py"]


def test_settings_named_only_by_their_words_are_found_in_the_project(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    (root / "pkg" / "limits.py").write_text(
        "SUPPORT_TOKENS = 999\n\n\nclass Limits:\n    answer_tokens: int = 2048\n    retries: int = 3\n")
    (root / "pkg" / "summary.py").write_text("MAX_LISTED = 40\n")
    index_project(store, project["id"])
    agent = KnowledgeAgent(store, settings, FakeOllama())
    found = agent._definitions(project["id"], "How many tokens may an answer have by default?", [], {})
    assert found and found[0]["definition"] == "Limits.answer_tokens"
    found = agent._definitions(project["id"], "How many entries does a summary list at most?", [], {})
    assert found and found[0]["definition"] == "MAX_LISTED"


def test_a_definition_from_a_source_an_external_session_wrote_carries_its_mark(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    source = store.find("sources", {"uri": str(root / "pkg" / "config.py"), "is_current": True}, columns=["id"])[0]["id"]
    metadata = store.find("sources", {"id": source})[0]["metadata"]
    store.update_where("sources", set_fields={"metadata": {**metadata, "origin_client": "cursor", "origin_evidence": "degraded"}},
                       where={"id": source})
    agent = KnowledgeAgent(store, settings, FakeOllama())
    found = agent._definitions(project["id"], "On which port does the cockpit listen by default?",
                               [{"source_id": "none", "text": "cockpit_port"}], {})
    marked = [item for item in found if item["source_id"] == source]
    assert marked and all(item["metadata"]["origin_evidence"] == "degraded" for item in marked)
    assert all(item["metadata"]["origin_client"] == "cursor" for item in marked)


def test_names_made_of_question_words_are_not_crowded_out_by_word_name_matches(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    # 250 fields named by a plain question word, sorting before the one the question spells out.
    (root / "pkg" / "crowd.py").write_text("".join(
        f"class A{index:03d}:\n    answer: int = {index}\n\n\n" for index in range(250)))
    (root / "pkg" / "limits.py").write_text("class Limits:\n    answer_tokens: int = 2048\n")
    index_project(store, project["id"])
    agent = KnowledgeAgent(store, settings, FakeOllama())
    found = agent._definitions(project["id"], "How many tokens may an answer have by default?", [], {})
    assert found and found[0]["definition"] == "Limits.answer_tokens"


def test_a_politely_phrased_question_keeps_the_words_that_spell_the_setting(workspace):  # noqa: F811
    from cairnmind.scip.definitions import pattern_words
    question = ("Could you please tell me, if you happen to know it, how many tokens an answer may have "
                "at most by default in this project?")
    assert {"token", "answer"} <= set(pattern_words(question))
    store, project, settings, root = _project(workspace)
    (root / "pkg" / "limits.py").write_text("class Limits:\n    answer_tokens: int = 2048\n")
    index_project(store, project["id"])
    found = KnowledgeAgent(store, settings, FakeOllama())._definitions(project["id"], question, [], {})
    assert found and found[0]["definition"] == "Limits.answer_tokens"


def test_a_test_constant_never_outranks_the_primary_definition_of_the_same_class():
    rows = [{"symbol": {"name": "DEFAULT_TIMEOUT", "kind": "constant"}, "path": "tests/test_client.py"},
            {"symbol": {"name": "Settings.timeout", "kind": "field", "owner": "Settings", "member": "timeout"},
             "path": "pkg/config.py"}]
    # One question word and a filler word is no full match, so the primary file decides.
    ranked = rank_definitions("What is the default timeout?", rows)
    assert [row["symbol"]["name"] for row in ranked] == ["Settings.timeout", "DEFAULT_TIMEOUT"]


PYPROJECT = '''[project]
name = "pkg"
version = "7.7.7"
requires-python = ">=9.9"

[tool.pytest.ini_options]
timeout = 41
'''


def test_a_hyphenated_key_made_of_question_words_matches_the_name_pattern():
    import re

    from cairnmind.scip.definitions import name_word_pattern, relevance
    pattern = name_word_pattern("Which Python version does this project require?")
    assert re.match(pattern, "requires-python") and re.match(pattern, "requires_python")
    assert not re.match(pattern, "requires-pythonic") and not re.match(pattern, "python")
    key = {"name": "project.requires-python", "kind": "field", "owner": "project", "member": "requires-python"}
    assert relevance("Which Python version does this project require?", key, "pyproject.toml") == (0, 1, 2, 1)


def test_keys_of_a_toml_file_are_found_as_definitions(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    (root / "pyproject.toml").write_text(PYPROJECT)
    index_project(store, project["id"])
    agent = KnowledgeAgent(store, settings, FakeOllama())
    found = agent._definitions(project["id"], "Which Python version does this project require?", [], {})
    assert found and found[0]["definition"] == "project.requires-python" and found[0]["path"] == "pyproject.toml"
    assert 'requires-python = ">=9.9"' in found[0]["text"]
    found = agent._definitions(project["id"], "What is the version of the project?", [], {})
    assert found and found[0]["definition"] == "project.version" and 'version = "7.7.7"' in found[0]["text"]


def test_a_name_with_one_question_word_is_found_through_its_file(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    (root / "pkg" / "journal.py").write_text("FLUSH_TIMEOUT = 7\n")
    (root / "pkg" / "billing.py").write_text("RETRY_TIMEOUT = 9\n")
    (root / "pkg" / "ledger.py").write_text("class JournalWriter:\n    flush_delay: int = 3\n")
    index_project(store, project["id"])
    agent = KnowledgeAgent(store, settings, FakeOllama())
    found = agent._definitions(project["id"], "What is the timeout of the journal?", [], {})
    # One word of the name and one of its file name: found, and first; the billing timeout shares
    # no second word. TIMEOUT_SECONDS of the fixture's config.py follows since a unit word stands
    # in a name like a filler word: it is a name made of the question's "timeout" alone.
    assert [item["definition"] for item in found] == ["FLUSH_TIMEOUT", "TIMEOUT_SECONDS"]
    found = agent._definitions(project["id"], "How long is the delay of the journal writer?", [], {})
    assert [item["definition"] for item in found] == ["JournalWriter.flush_delay"]  # through its class


def test_a_value_written_only_as_a_parameter_default_is_found(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    (root / "pkg" / "worker.py").write_text(
        "def poll(queue, interval_seconds: float = 13.5, label=None):\n    return queue\n")
    index_project(store, project["id"])
    agent = KnowledgeAgent(store, settings, FakeOllama())
    found = agent._definitions(project["id"], "How many seconds is the poll interval by default?", [], {})
    assert found and found[0]["definition"] == "poll.interval_seconds"
    assert found[0]["definition_kind"] == "parameter" and "interval_seconds: float = 13.5" in found[0]["text"]


def test_a_parameter_that_shares_one_word_with_the_question_is_not_shown():
    # A parameter's name is local to its function: "size" or "timeout" alone says little about
    # which value is asked. It counts when the question spells it or names it with its words only.
    rows = [{"symbol": {"name": "read.timeout", "kind": "parameter", "owner": "read", "member": "timeout"},
             "path": "pkg/net.py"},
            {"symbol": {"name": "poll.interval_seconds", "kind": "parameter", "owner": "poll",
                        "member": "interval_seconds"}, "path": "pkg/worker.py"},
            {"symbol": {"name": "TIMEOUT", "kind": "constant"}, "path": "pkg/net.py"}]
    ranked = rank_definitions("What is the read timeout of the poll, in seconds?", rows)
    assert [row["symbol"]["name"] for row in ranked] == ["TIMEOUT"]
    ranked = rank_definitions("What is the poll interval in seconds?", rows)
    assert [row["symbol"]["name"] for row in ranked] == ["poll.interval_seconds"]
    ranked = rank_definitions("What does read.timeout default to?", rows)
    assert [row["symbol"]["name"] for row in ranked][0] == "read.timeout"


def test_resolving_definitions_costs_a_bounded_number_of_queries(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    if store.backend.backend_kind == "sqlite":
        pytest.skip("counts the raw statements ArcadeDB receives (21 for one definition); SQLite is sent none")
    agent = KnowledgeAgent(store, settings, FakeOllama())
    hits = [{"source_id": "none", "text": 'getattr(settings, "cockpit_port", 5102)\nTIMEOUT_SECONDS'}]
    counted, real_query, real_command = [], store.query, store.command
    store.query = lambda *args, **kwargs: counted.append(args[0]) or real_query(*args, **kwargs)
    store.command = lambda *args, **kwargs: counted.append(args[0]) or real_command(*args, **kwargs)
    try:
        found = agent._definitions(project["id"], "On which port does the cockpit listen by default?", hits, {})
    finally:
        store.query, store.command = real_query, real_command
    assert found and len(found) <= MAX_DEFINITIONS
    print(f"definitions={len(found)} queries={len(counted)}")
    # Project, roots, the worktree's sources (two), code names, word names, names made of question
    # words, names with one question word in a file or class with one; then one freshness check per
    # definition.
    assert len(counted) <= 9 + 12 * len(found)


def test_unit_and_joining_words_of_a_name_need_not_be_in_the_question(workspace):  # noqa: F811
    store, project, settings, root = _project(workspace)
    (root / "pkg" / "writer.py").write_text(
        "ROWS_PER_BATCH = 8\nMAX_BLOB_BYTES = 2 * 1024\nBATCH_OWNER_ROWS = 5\n\n\n"
        "class Options:\n    refresh_seconds: float = 10.0\n    refresh_owner: str = 'x'\n")
    index_project(store, project["id"])
    agent = KnowledgeAgent(store, settings, FakeOllama())

    def names(question):
        return [item["definition"] for item in agent._definitions(project["id"], question, [], {})]

    # "per", "bytes" and "seconds" say how the value is counted; "owner" is a word of its own.
    assert names("How many rows does one batch write at most?")[0] == "ROWS_PER_BATCH"
    assert names("How large may a blob be?") == ["MAX_BLOB_BYTES"]
    assert names("How often does the refresh run by default?") == ["Options.refresh_seconds"]


def test_a_unit_word_alone_is_not_a_match():
    import re

    from cairnmind.scip.definitions import name_word_pattern, relevance
    question = "How large may a blob be?"
    pattern = re.compile(name_word_pattern(question))
    assert pattern.match("max_blob_bytes") and pattern.match("blob_count")
    assert not pattern.match("max_bytes") and not pattern.match("bytes_per_count")
    assert not pattern.match("blob_owner_bytes")
    # Two question words with a joining word between them are a full match; one is not.
    assert relevance("How many rows does one batch write?", {"name": "ROWS_PER_BATCH"}, "pkg/w.py")[1] == 1
    assert relevance(question, {"name": "MAX_BLOB_BYTES"}, "pkg/w.py")[:3] == (0, 0, 1)


def test_a_name_word_matches_a_question_word_that_begins_with_it(workspace):  # noqa: F811
    from cairnmind.scip.definitions import relevance
    store, project, settings, root = _project(workspace)
    (root / "pkg" / "engine.py").write_text(
        "class Engine:\n    arcade_version: str = '26.1'\n    arc_version: str = '1'\n    vers_arcade: int = 2\n")
    index_project(store, project["id"])
    agent = KnowledgeAgent(store, settings, FakeOllama())
    question = "Which ArcadeDB version is installed by default?"
    found = agent._definitions(project["id"], question, [], {})
    assert found[0]["definition"] == "Engine.arcade_version"
    assert relevance(question, {"name": "Engine.arcade_version", "member": "arcade_version"}, "pkg/e.py")[1] == 1
    # Shorter than PREFIX_CHARS: "arc" is not "arcadedb", and "vers" is not "version".
    assert relevance(question, {"name": "Engine.arc_version", "member": "arc_version"}, "pkg/e.py")[1] == 0
    assert relevance(question, {"name": "Engine.vers_arcade", "member": "vers_arcade"}, "pkg/e.py")[1] == 0


def test_a_value_ranks_before_a_class_or_function_that_shares_as_many_words():
    question = "How many steps may the knowledge agent take for one answer by default?"
    rows = [{"symbol": {"name": "prepare_answer_schema", "kind": "function"}, "path": "pkg/answer_contract.py"},
            {"symbol": {"name": "AnswerLog", "kind": "class"}, "path": "pkg/answer_log.py"},
            {"symbol": {"name": "ANSWER_INSTRUCTION", "kind": "constant"}, "path": "pkg/agent.py"},
            {"symbol": {"name": "ANSWER_FORMAT", "kind": "constant"}, "path": "pkg/formats.py"},
            {"symbol": {"name": "Settings.max_steps", "kind": "field", "owner": "Settings", "member": "max_steps"},
             "path": "pkg/config.py"}]
    ranked = [row["symbol"]["name"] for row in rank_definitions(question, rows)]
    # Values first; among them the file that shares a word, then the name whose question word
    # fewer candidate names have: "steps" is in one name, "answer" in four.
    assert ranked == ["ANSWER_INSTRUCTION", "Settings.max_steps", "ANSWER_FORMAT",
                      "prepare_answer_schema", "AnswerLog"]
    # A class that shares more words than any value still comes first.
    agent = {"symbol": {"name": "KnowledgeAgent", "kind": "class"}, "path": "pkg/agent.py"}
    assert [row["symbol"]["name"] for row in rank_definitions(question, [*rows, agent])][0] == "KnowledgeAgent"
