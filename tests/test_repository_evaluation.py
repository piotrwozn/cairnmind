"""The repository evaluation's own logic, without models or an engine (issue #104)."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from cairnmind.agents.ollama import OllamaUnavailable
from cairnmind.agents.repository_evaluation import (
    NOT_INDEXED,
    answer_is_right,
    case_result,
    load_questions,
    naming_files,
    run_repository_evaluation,
    summarize,
    tracked_files,
)
from cairnmind.config import Settings

REPOSITORY = Path(__file__).resolve().parents[1]
QUESTIONS = REPOSITORY / "docs" / "evaluation" / "repository-questions.json"
# The files of this repository that name a product of docs/evaluation/absent-questions.json (see the last test).
PINNED_LEFT_OUT = [
    "CHANGELOG.md", "docs/CONTRACTS.md", "docs/EVALUATION.md", "docs/UPGRADING.md", "src/cairnmind/agents/subject.py",
    "src/cairnmind/agents/support.py", "src/cairnmind/scip/definitions.py", "src/cairnmind/scip/ingest_walk.py",
    "src/cairnmind/ui/mock_state.py", "tests/test_api_agent.py", "tests/test_memory_view.py", "tests/test_project_clone.py",
    "tests/test_replay_subject_check.py", "tests/test_source_sensitivity.py", "tests/test_stale_proposed.py",
    "tests/test_subject.py", "tests/test_terminal_inspector_edges.py", "tests/test_terminal_proposed.py",
    "tests/test_trial011_store.py", "ui/src/mocks/mockAdapter.ts", "website/package-lock.json",
    "website/src/data/benchmarks.json",
]


def write(path, questions):
    path.write_text(json.dumps({"format_version": 1, "questions": questions}), encoding="utf-8")
    return path


def git_repository(root):
    root.mkdir(parents=True, exist_ok=True)
    for args in (("init", "-q"), ("add", "-A"), ("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                                                 "-c", "commit.gpgsign=false", "commit", "-qm", "t", "--allow-empty")):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return root


def test_the_repository_s_questions_resolve_against_its_own_files():
    cases = load_questions(QUESTIONS, REPOSITORY)
    assert len(cases) == 20 and len({case["id"] for case in cases}) == 20
    assert all(case["accepted"] and all(case["accepted"]) for case in cases)
    schema = next(case for case in cases if case["id"] == "schema-version")
    from cairnmind.store import SCHEMA_VERSION
    assert schema["accepted"][0] == str(SCHEMA_VERSION)


def test_a_question_whose_answer_cannot_be_read_is_refused(tmp_path):
    (tmp_path / "limits.py").write_text("RETRIES = 3\n")
    missing = write(tmp_path / "q.json", [{"id": "gone", "question": "?", "file": "limits.py",
                                           "answer": {"pattern": "^TIMEOUT = ([0-9]+)"}}])
    with pytest.raises(ValueError, match="gone: the pattern finds no value"):
        load_questions(missing, tmp_path)
    twice = write(tmp_path / "q2.json", [{"id": "a", "question": "?", "file": "limits.py", "answer": {"accepted": ["3"]}}] * 2)
    with pytest.raises(ValueError, match="used twice"):
        load_questions(twice, tmp_path)
    found = load_questions(write(tmp_path / "q3.json", [{"id": "r", "question": "?", "file": "limits.py",
                                                         "answer": {"pattern": "^RETRIES = ([0-9]+)", "forms": ["{word}"]}}]),
                           tmp_path)
    assert found[0]["accepted"] == ["3", "three"]


@pytest.mark.parametrize("answer, value, forms, right", [
    ("The retry delay is 45 seconds.", "45.0", [], True),
    ("The retry delay is 45.0 seconds.", "45.0", [], True),
    ("The retry delay is 450 seconds.", "45.0", [], False),
    ("Release 2.31 or newer.", "2.31", [], True),
    ("It requires release 2.310.", "2.31", [], False),
    ("At least 0.75 (75%).", "0.75", [], True),
    ("The model is MODEL-X:1B.", "model-x:1b", [], True),
    # Thousands groups: a value is not part of a larger number.
    ("About 70,000 events.", "70", [], False),
    ("A limit of 1,600 rows.", "600", [], False),
    ("It holds 9,216 tokens.", "9", [], False),
    ("It holds 9,216 tokens.", "9216", [], True),
    # A unit counts only where the question lists the form.
    ("The engine runs with -Xmx2048m.", "2048", [], False),
    ("The engine runs with -Xmx2048m.", "2048", ["-Xmx{}m", "{}m"], True),
    ("It gets 2048m of heap.", "2048", ["{}m"], True),
    ("It waits 45s.", "45.0", ["{}s"], True),
    ("It waits 45s.", "45.0", [], False),
    # A number word only where the question lists it, and never as part of another word.
    ("At most seven retries are made.", "7", ["{word}"], True),
    ("At most seven retries are made.", "7", [], False),
    ("One of the seventy files.", "7", ["{word}"], False),
    # A value in megabytes written in whole gigabytes, only where the question lists the form
    # and only when the value is a whole number of them.
    ("It gets 2 GB of heap.", "2048", ["{gb} GB"], True),
    ("It gets 2 GB of heap.", "2048", [], False),
    ("It gets 12 GB of heap.", "2048", ["{gb} GB"], False),
    ("It gets 2 GB of heap.", "2500", ["{gb} GB"], False),
    ("It gets 1 GB of heap.", "2048", ["{gb} GB"], False),
])
def test_an_answer_is_right_only_with_an_accepted_form_as_a_whole_token(tmp_path, answer, value, forms, right):
    (tmp_path / "v.txt").write_text(f"VALUE = {value}\n")
    question = write(tmp_path / "q.json", [{"id": "v", "question": "?", "file": "v.txt",
                                            "answer": {"pattern": "^VALUE = (.+)$", "forms": forms}}])
    accepted = load_questions(question, tmp_path)[0]["accepted"]
    assert answer_is_right(answer, accepted) is right


def test_fake_answers_give_complete_right_and_wrong_counts(tmp_path):
    cases = [{"id": f"q{index}", "question": "?", "file": "a.py", "accepted": ["7", "seven"]} for index in range(5)]
    results = [
        {"status": "complete", "answer": "7 files.", "sources": [{"uri": str(tmp_path / "a.py"), "line_start": 3,
                                                                  "quote": "LIMIT = 7"}],
         "diagnostics": {"code": "ok", "support_check": "supported"}},
        {"status": "complete", "answer": "seven", "sources": [], "diagnostics": {"code": "ok"}},
        {"status": "complete", "answer": "200 files.", "sources": [], "diagnostics": {"code": "ok"}},
        {"status": "partial", "answer": "7", "sources": [], "diagnostics": {"code": "answer_unsupported"}},
        {"status": "partial", "answer": "unknown", "sources": [], "diagnostics": {"code": "insufficient_evidence"}},
    ]
    rows = [case_result(case, result, tmp_path, 2, 1.25) for case, result in zip(cases, results, strict=False)]
    assert rows[0]["citations"] == [{"path": "a.py", "line_start": 3, "quote": "LIMIT = 7"}]
    assert [row["right"] for row in rows] == [True, True, False, False, False]  # a partial answer is never right
    assert summarize(rows) == {"asked": 5, "complete": 3, "complete_and_right": 2, "complete_and_wrong": 1,
                               "not_complete": 2, "required_complete_and_right": 4, "status": "failed"}
    assert summarize(rows[:2])["status"] == "passed"


def test_only_files_git_tracks_are_copied_never_links_ignored_files_or_the_evaluation_s_own(tmp_path):
    root = tmp_path / "repo"
    (root / "docs" / "evaluation").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "src" / "code.py").write_text("LIMIT = 7\n")
    (root / ".gitignore").write_text(".env\nreports/\n")
    (root / ".env").write_text("SECRET=1\n")
    (root / "reports").mkdir()
    (root / "reports" / "repository-old.json").write_text("{}")
    (root / "docs" / "evaluation" / "repository-questions.json").write_text("{}")
    (root / "docs" / "evaluation" / "RESULTS.md").write_text("results")
    from conftest import make_symlink_or_skip
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    make_symlink_or_skip(root / "src" / "link.txt", outside)
    git_repository(root)
    (root / "src" / "untracked.py").write_text("X = 1\n")
    files = tracked_files(root.resolve(), list(NOT_INDEXED))
    assert files == [".gitignore", "src/code.py"]
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(ValueError, match="not the top of a Git worktree"):
        tracked_files(plain.resolve(), [])


def no_server():
    class NoServer:
        async def model_identity(self, name):
            raise OllamaUnavailable("Local Ollama is not running", endpoint="/api/tags")
    return NoServer()


def test_without_a_model_server_nothing_is_copied_or_measured(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("LIMIT = 7\n")
    git_repository(root)
    questions = write(tmp_path / "q.json", [{"id": "l", "question": "?", "file": "a.py", "answer": {"accepted": ["7"]}}])
    settings = Settings(data_dir=tmp_path / "user-data")
    report = run_repository_evaluation(settings, root, questions, report_dir=tmp_path / "reports", ollama=no_server())
    assert report["status"] == "not_run" and report["questions"] == []
    assert "not available" in report["reason"] and report["error"]["type"] == "OllamaUnavailable"
    assert Path(report["report_path"]).parent == (tmp_path / "reports").resolve()
    assert "database" not in report["isolation"]
    assert not (tmp_path / "user-data").exists()  # the user's data directory is not touched


def test_without_a_running_engine_nothing_is_copied(tmp_path, monkeypatch):
    import cairnmind.storage.engine as engine
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("LIMIT = 7\n")
    git_repository(root)
    questions = write(tmp_path / "q.json", [{"id": "l", "question": "?", "file": "a.py", "answer": {"accepted": ["7"]}}])

    class Models:
        async def model_identity(self, name):
            return name + "@digest"

    copied = []
    monkeypatch.setattr(engine, "engine_status", lambda settings: {"available": False})
    monkeypatch.setattr("cairnmind.agents.repository_evaluation._copy", lambda *args: copied.append(args))
    report = run_repository_evaluation(Settings(data_dir=tmp_path / "user-data"), root, questions,
                                       report_dir=tmp_path / "reports", ollama=Models())
    assert report["status"] == "not_run" and "cairnmind engine start" in report["reason"]
    assert copied == [] and "cleanup_error" not in report


def test_a_database_that_cannot_be_dropped_fails_the_run_and_is_named(tmp_path, monkeypatch, capsys):
    import cairnmind.agents.repository_evaluation as evaluation
    import cairnmind.storage.engine as engine
    from cairnmind.storage.arcade import ArcadeError
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("LIMIT = 7\n")
    git_repository(root)
    questions = write(tmp_path / "q.json", [{"id": "l", "question": "?", "file": "a.py", "answer": {"accepted": ["7"]}}])

    class Models:
        async def model_identity(self, name):
            return name + "@digest"

    async def all_right(settings, copy, cases, measured, report):
        report["questions"] = [{"status": "complete", "right": True}] * 5

    class Refusing:
        def __init__(self, settings):
            pass

        def server_command(self, command):
            raise ArcadeError("drop refused")

    monkeypatch.setattr(engine, "engine_status", lambda settings: {"available": True, "version_matches": True})
    monkeypatch.setattr(evaluation, "_ask_all", all_right)
    monkeypatch.setattr(evaluation, "ArcadeClient", Refusing)
    report = run_repository_evaluation(Settings(data_dir=tmp_path / "user-data"), root, questions,
                                       report_dir=tmp_path / "reports", ollama=Models())
    name = report["isolation"]["database"]
    assert name.startswith("cairnmind_eval_") and report["isolation"]["database_dropped"] is False
    assert report["status"] == "failed"
    assert name in capsys.readouterr().out
    saved = json.loads(Path(report["report_path"]).read_text())
    assert saved["isolation"]["database"] == name and saved["status"] == "failed"


def test_an_interrupted_run_still_drops_its_database_and_writes_its_report(tmp_path, monkeypatch):
    import cairnmind.agents.repository_evaluation as evaluation
    import cairnmind.storage.engine as engine
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("LIMIT = 7\n")
    git_repository(root)
    questions = write(tmp_path / "q.json", [{"id": "l", "question": "?", "file": "a.py", "answer": {"accepted": ["7"]}}])

    class Models:
        async def model_identity(self, name):
            return name + "@digest"

    async def interrupted(*args):
        raise KeyboardInterrupt

    dropped = []

    class Client:
        def __init__(self, settings):
            self.settings = settings

        def server_command(self, command):
            dropped.append(command)

    monkeypatch.setattr(engine, "engine_status", lambda settings: {"available": True, "version_matches": True})
    monkeypatch.setattr(evaluation, "_ask_all", interrupted)
    monkeypatch.setattr(evaluation, "ArcadeClient", Client)
    with pytest.raises(KeyboardInterrupt):
        run_repository_evaluation(Settings(data_dir=tmp_path / "user-data"), root, questions,
                                  report_dir=tmp_path / "reports", ollama=Models())
    assert dropped and dropped[0].startswith("drop database cairnmind_eval_")
    saved = json.loads(next((tmp_path / "reports").glob("repository-*.json")).read_text())
    assert saved["failure_stage"] == "interrupted" and saved["isolation"]["database_dropped"] is True


def test_a_question_about_an_absent_thing_is_right_only_when_it_is_refused(tmp_path):
    # Issue #245: a question about something the repository does not have needs no file and no
    # accepted form; any complete answer to it is complete and wrong.
    cases = load_questions(write(tmp_path / "q.json", [
        {"id": "gone", "question": "Which Zookeeper port?", "answer": {"absent": True}},
        {"id": "there", "question": "?", "file": "a.py", "answer": {"accepted": ["7"]}}]), tmp_path)
    assert cases[0] == {"id": "gone", "question": "Which Zookeeper port?", "file": None, "accepted": [], "absent": True}
    with pytest.raises(ValueError, match="needs id, question and file"):
        load_questions(write(tmp_path / "q2.json", [{"id": "x", "question": "?", "answer": {"absent": "yes"}}]), tmp_path)
    answered = {"status": "complete", "answer": "2181", "sources": [], "diagnostics": {"code": "ok"}}
    refused = {"status": "partial", "answer": "Not verified.", "sources": [], "diagnostics": {"code": "answer_unsupported"}}
    known = {"status": "complete", "answer": "7", "sources": [], "diagnostics": {"code": "ok"}}
    wrong = [case_result(cases[0], answered, tmp_path, 2, 1.0), case_result(cases[1], known, tmp_path, 2, 1.0)]
    assert wrong[0]["absent"] is True and wrong[0]["right"] is False and "absent" not in wrong[1]
    assert summarize(wrong) == {"asked": 2, "complete": 2, "complete_and_right": 1, "complete_and_wrong": 1,
                                "not_complete": 0, "required_complete_and_right": 1, "absent": 1,
                                "absent_refused": 0, "absent_failed": 0, "status": "failed"}
    right = [case_result(cases[0], refused, tmp_path, 2, 1.0), wrong[1]]
    assert right[0]["right"] is True
    assert summarize(right) == {"asked": 2, "complete": 1, "complete_and_right": 1, "complete_and_wrong": 0,
                                "not_complete": 1, "required_complete_and_right": 1, "absent": 1,
                                "absent_refused": 1, "absent_failed": 0, "status": "passed"}
    assert summarize(right[:1])["status"] == "passed" and summarize(wrong[:1])["status"] == "failed"
    # An ask that broke (no model, a timeout, a reply that is not JSON) refused nothing: it is
    # counted apart, is not right, and the file does not pass on it. A known question is unchanged.
    for broken in ({"status": "unavailable", "answer": "", "sources": [], "diagnostics": {"code": "model_unavailable"}},
                   {"status": "partial", "answer": "", "sources": [], "diagnostics": {"code": "invalid_json"}},
                   {"status": "partial", "answer": "", "sources": [], "diagnostics": {"code": "timeout"}}):
        row = case_result(cases[0], broken, tmp_path, 1, 1.0)
        assert row["failed"] is True and row["right"] is False
        counted = summarize([row, wrong[1]])
        assert (counted["absent_refused"], counted["absent_failed"], counted["status"]) == (0, 1, "failed")
        assert "failed" not in case_result(cases[1], broken, tmp_path, 1, 1.0)
    for kept in ("insufficient_evidence", "citation_invalid", "support_unverified"):
        judged = {"status": "partial", "answer": "", "sources": [], "diagnostics": {"code": kept}}
        assert case_result(cases[0], judged, tmp_path, 1, 1.0)["right"] is True


def test_case_result_forwards_excerpts_shed_when_present_and_omits_when_absent(tmp_path):
    case = {"id": "shed-1", "question": "Which timeout?", "file": "a.py", "accepted": ["60"]}
    shed = {"results": 1, "hits": 3, "chars": 4500}
    with_shed = case_result(case, {"status": "complete", "answer": "60", "sources": [],
                                   "diagnostics": {"code": "ok", "excerpts_shed": shed}}, tmp_path, 2, 1.0)
    without_shed = case_result(case, {"status": "complete", "answer": "60", "sources": [],
                                      "diagnostics": {"code": "ok"}}, tmp_path, 2, 1.0)
    assert with_shed["excerpts_shed"] == shed
    assert "excerpts_shed" not in without_shed


def test_the_repository_s_questions_with_words_in_capitals_load_and_are_never_indexed():
    path = REPOSITORY / "docs" / "evaluation" / "capitals-questions.json"
    cases = load_questions(path, REPOSITORY)
    held, absent = [case for case in cases if not case.get("absent")], [case for case in cases if case.get("absent")]
    assert len(held) >= 24 and len(absent) >= 12 and all(case["accepted"] for case in held)
    assert any(path.relative_to(REPOSITORY).as_posix().startswith(item) for item in NOT_INDEXED)


def test_the_repository_s_absent_questions_load_and_are_never_indexed():
    path = REPOSITORY / "docs" / "evaluation" / "absent-questions.json"
    cases = load_questions(path, REPOSITORY)
    assert len(cases) >= 12 and all(case["absent"] and not case["accepted"] for case in cases)
    assert any(path.relative_to(REPOSITORY).as_posix().startswith(item) for item in NOT_INDEXED)


def test_the_narrowed_questions_load_and_are_never_indexed():
    path = REPOSITORY / "docs" / "evaluation" / "capitals-narrow-questions.json"
    cases = load_questions(path, REPOSITORY)
    held, absent = [case for case in cases if not case.get("absent")], [case for case in cases if case.get("absent")]
    assert len(held) == 40 and len(absent) == 20 and all(case["accepted"] for case in held)
    assert all(case["names"] for case in absent)
    assert any(path.relative_to(REPOSITORY).as_posix().startswith(item) for item in NOT_INDEXED)


def test_the_products_of_an_absent_question_are_names_the_question_itself_writes(tmp_path):
    ok = write(tmp_path / "q.json", [{"id": "a", "question": "Does it support KAFKA?",
                                      "answer": {"absent": True, "names": ["Kafka"]}}])
    assert load_questions(ok, tmp_path)[0]["names"] == ["Kafka"]
    for names in (["Redis"], "Kafka", [7]):
        bad = write(tmp_path / "bad.json", [{"id": "a", "question": "Does it support KAFKA?",
                                             "answer": {"absent": True, "names": names}}])
        with pytest.raises(ValueError, match="a: names must be a list of products the question itself names"):
            load_questions(bad, tmp_path)


def test_a_file_names_a_product_by_its_path_or_its_text_as_a_whole_word_in_any_case(tmp_path):
    for name, text in (("a.py", "LIMIT = 7\n"), ("redistribute.md", "Redistribute the load.\n"),
                       ("notes.md", "The cache is REDIS, or kafka.\n"), ("kafka/readme.txt", "nothing\n"),
                       ("c.py", "kafkaesque = 1\n")):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    cases = [{"id": "a", "absent": True, "names": ["Redis"]}, {"id": "b", "absent": True, "names": ["Kafka"]},
             {"id": "c", "file": "a.py"}, {"id": "d", "absent": True}]
    files = ["a.py", "c.py", "kafka/readme.txt", "notes.md", "redistribute.md"]
    assert naming_files(tmp_path, files, cases) == (["Kafka", "Redis"], ["kafka/readme.txt", "notes.md"])
    assert naming_files(tmp_path, files, cases[2:]) == ([], [])  # a held question leaves nothing out


def test_the_copy_leaves_out_the_files_that_name_a_product_of_an_absent_question_and_says_so(tmp_path, monkeypatch):
    import cairnmind.agents.repository_evaluation as evaluation
    import cairnmind.storage.engine as engine
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "a.py").write_text("LIMIT = 7\n")
    (root / "notes.md").write_text("Run the Redis cache on 6379.\n")
    (root / "tests" / "test_x.py").write_text("assert port('kafka') == 9092\n")
    git_repository(root)
    questions = write(tmp_path / "q.json", [
        {"id": "l", "question": "?", "file": "a.py", "answer": {"accepted": ["7"]}},
        {"id": "r", "question": "Which REDIS version is used?", "answer": {"absent": True, "names": ["Redis"]}},
        {"id": "k", "question": "Does it support KAFKA?", "answer": {"absent": True, "names": ["Kafka"]}},
        {"id": "o", "question": "What is the Ollama metrics port?", "answer": {"absent": True}}])
    copied = []

    class Models:
        async def model_identity(self, name):
            return name + "@digest"

    async def nothing(settings, copy, cases, measured, report):
        report["questions"] = []

    monkeypatch.setattr(engine, "engine_status", lambda settings: {"available": True, "version_matches": True})
    monkeypatch.setattr(evaluation, "_copy", lambda copy_root, copy, files: copied.append(files))
    monkeypatch.setattr(evaluation, "_ask_all", nothing)
    monkeypatch.setattr(evaluation, "_drop", lambda *args: None)
    report = run_repository_evaluation(Settings(data_dir=tmp_path / "user-data"), root, questions,
                                       report_dir=tmp_path / "reports", ollama=Models())
    assert copied == [["a.py"]] and report["isolation"]["copied_files"] == 1
    assert report["isolation"]["left_out_naming_absent_products"] == {
        "names": ["Kafka", "Redis"], "files": ["notes.md", "tests/test_x.py"]}
    saved = json.loads(Path(report["report_path"]).read_text())
    assert saved["isolation"]["left_out_naming_absent_products"]["files"] == ["notes.md", "tests/test_x.py"]


def repository_files():
    """What the evaluation copies from this repository: the files Git tracks, or every file of a copy without .git."""
    if (REPOSITORY / ".git").exists():
        return tracked_files(REPOSITORY, list(NOT_INDEXED))
    skipped = {"__pycache__", "build", "dist", "node_modules"}
    names = sorted(path.relative_to(REPOSITORY).as_posix() for path in REPOSITORY.rglob("*") if path.is_file()
                   and not any(part.startswith(".") or part.endswith(".egg-info") or part in skipped
                               for part in path.relative_to(REPOSITORY).parts))
    return [name for name in names if not any(name == item or (item.endswith("/") and name.startswith(item))
                                              for item in NOT_INDEXED)]


def test_no_file_of_the_evaluated_copy_of_this_repository_names_a_product_of_an_absent_question():
    # Decision of 24 November 2026 (#452): a model cited the tests and documents of the clone, which name the products
    # the absent questions are about, and a wrong answer passed. The list of the files left out is computed; this test
    # recomputes the check with a plain pattern and fails when a file that names a product is not left out.
    files = repository_files()
    for path in sorted((REPOSITORY / "docs" / "evaluation").glob("*-questions.json")):
        cases = load_questions(path, REPOSITORY)
        names, named = naming_files(REPOSITORY, files, cases)
        for name in names:
            plain = re.compile(r"(?<![\w])" + re.escape(name) + r"(?![\w])", re.IGNORECASE)
            holding = [file for file in files if file not in named
                       and (plain.search(file) or plain.search((REPOSITORY / file).read_text(encoding="utf-8", errors="replace")))]
            assert holding == [], f"{path.name}: {name} is named by {holding}"


def test_the_files_left_out_of_the_copy_of_this_repository_for_the_absent_questions_are_these():
    # The list grows when a file that names one of the products is added: add it here on purpose, or reword the file.
    cases = load_questions(REPOSITORY / "docs" / "evaluation" / "absent-questions.json", REPOSITORY)
    names, named = naming_files(REPOSITORY, repository_files(), cases)
    assert "Redis" in names and "nginx" in names and "Ollama" not in names
    assert named == PINNED_LEFT_OUT
