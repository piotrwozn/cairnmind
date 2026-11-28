"""Server mode of the engine tests (#218): the leave-out list stays true, and the CI job stays beside the required ones.

No server is needed here: the `server-tests` CI job is the one that runs the engine tests against one.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from conftest import LEFT_OUT_ON_A_SERVER, created_as_root, left_out_reason, server_under_test

from cairnmind.storage.arcade import ArcadeError

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github" / "workflows" / "ci.yml").read_text()


@pytest.mark.parametrize("entry", sorted(LEFT_OUT_ON_A_SERVER))
def test_every_left_out_entry_still_exists_and_has_a_reason(entry):
    module, _, name = entry.partition("::")
    source = ROOT / "tests" / f"{module}.py"
    assert source.is_file(), f"{entry}: {source.name} is gone, remove it from LEFT_OUT_ON_A_SERVER"
    assert not name or f"def {name}(" in source.read_text(), f"{entry}: no such test, remove it from LEFT_OUT_ON_A_SERVER"
    reason = LEFT_OUT_ON_A_SERVER[entry]
    assert len(reason.split()) >= 4 and not reason.endswith("."), f"{entry}: one plain sentence"


def test_a_module_or_one_test_is_left_out_by_name():
    assert left_out_reason("test_cli", "test_cli_evaluation_skip_claude_is_explicit_and_remains_not_run")
    assert left_out_reason("test_cli", "test_another") is None


def test_server_mode_needs_the_address_and_the_password_file_together(monkeypatch, tmp_path):
    for name in ("CAIRNMIND_TEST_ARCADE_SERVER_URL", "DEVBRAIN_TEST_ARCADE_SERVER_URL",
                 "CAIRNMIND_TEST_ARCADE_SERVER_PASSWORD_FILE", "DEVBRAIN_TEST_ARCADE_SERVER_PASSWORD_FILE"):
        monkeypatch.delenv(name, raising=False)
    assert server_under_test() is None
    monkeypatch.setenv("CAIRNMIND_TEST_ARCADE_SERVER_URL", "http://127.0.0.1:1")
    with pytest.raises(pytest.UsageError):
        server_under_test()
    from conftest import make_world_readable

    from cairnmind.pal import private_files
    secret = tmp_path / "root-password"
    secret.write_text("a-long-enough-secret\n", encoding="utf-8")
    private_files.make_private(secret)
    monkeypatch.setenv("CAIRNMIND_TEST_ARCADE_SERVER_PASSWORD_FILE", str(secret))
    assert server_under_test() == ("http://127.0.0.1:1", "a-long-enough-secret")
    make_world_readable(secret)
    with pytest.raises(pytest.UsageError, match="0600|owner-only"):
        server_under_test()


def test_the_default_ports_of_an_installation_are_never_a_server_of_the_tests(monkeypatch, tmp_path):
    from cairnmind.pal import private_files
    secret = tmp_path / "root-password"
    secret.write_text("a-long-enough-secret\n", encoding="utf-8")
    private_files.make_private(secret)
    monkeypatch.setenv("CAIRNMIND_TEST_ARCADE_SERVER_PASSWORD_FILE", str(secret))
    for port in (2480, 8765):
        monkeypatch.setenv("CAIRNMIND_TEST_ARCADE_SERVER_URL", f"http://127.0.0.1:{port}")
        with pytest.raises(pytest.UsageError, match="default port"):
            server_under_test()


def test_a_test_that_asks_for_the_products_own_path_gets_no_database_created_for_it():
    class Template:
        paused = True

    class Client:
        database = "prefix_x"

        def database_exists(self):
            raise AssertionError("created as root although the test asked for the product's own path")

    assert created_as_root(lambda client: "original", "prefix", Template)(Client()) == "original"


def test_two_clients_creating_the_same_database_at_once_both_succeed():
    class Template:
        paused = False

    class Client:
        database = "prefix_x"
        checks = 0

        def database_exists(self):
            self.checks += 1
            return self.checks > 1  # absent before the create, there after the other client's create won

        def server_command(self, command):
            raise ArcadeError("database already exists")

    created_as_root(lambda client: "original", "prefix", Template)(Client())
    stays_absent = Client()
    stays_absent.database_exists = lambda: False
    with pytest.raises(ArcadeError):
        created_as_root(lambda client: "original", "prefix", Template)(stays_absent)


def test_the_server_job_runs_java_and_a_summary_that_cannot_hide_a_failed_import():
    job = WORKFLOW.split("\n  server-tests:\n", 1)[1].split("\n  coverage-badge:\n", 1)[0]
    assert "actions/setup-java" in job
    summary = job.split("Say what is tested and what is left out", 1)[1].split("- run:", 1)[0]
    assert "shell: bash" in summary


def test_the_size_test_has_a_job_of_its_own_that_no_other_job_selects():
    """#362: the restore of a store of 81,488 vertices takes minutes, so it is marked `slow_size` and runs on main and by hand."""
    job = WORKFLOW.split("\n  restore-size:\n", 1)[1].split("\n  coverage-badge:\n", 1)[0]
    full = WORKFLOW.split("\n  full-tests:\n", 1)[1].split("\n  coverage-tests:\n", 1)[0]
    # Changed on purpose (#9006): the gate waits for it, and it runs on a pull request that touches the store.
    assert "restore-size" in full and "\n    needs: changes\n" in job and "secrets." not in job
    assert "github.event_name != 'pull_request'" in job and "needs.changes.outputs.heavy == 'true'" in job
    assert "actions/setup-java" in job
    assert "CAIRNMIND_ARCADE_DIST" in job and "-m slow_size tests/test_restore_size.py" in job
    assert "-m slow_size" not in WORKFLOW.replace(job, "")  # no other job selects it


def test_ci_runs_the_server_tests_in_a_job_the_gate_waits_for_and_that_needs_no_secret():
    job = WORKFLOW.split("\n  server-tests:\n", 1)[1].split("\n  coverage-badge:\n", 1)[0]
    full = WORKFLOW.split("\n  full-tests:\n", 1)[1].split("\n  coverage-tests:\n", 1)[0]
    # Changed on purpose (#9006): `full-tests` waits for it, and it runs on a pull request that touches the store.
    assert "server-tests" in full
    assert "\n    needs: changes\n" in job and "needs.changes.outputs.heavy == 'true'" in job and "secrets." not in job
    assert "config.ARCADE_IMAGE_DIGEST" in job and "-m arcade" in job
    assert "CAIRNMIND_TEST_ARCADE_SERVER_URL" in job and "CAIRNMIND_TEST_ARCADE_SERVER_PASSWORD_FILE" in job
    assert "docker rm -f" in job and "if: ${{ always() }}" in job
