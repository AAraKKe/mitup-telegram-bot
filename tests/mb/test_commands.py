import shutil
from pathlib import Path

import pytest
from command_recording import CommandRecorder
from mb.main import app
from typer.testing import CliRunner

from mb import console, docs_diff, runner

cli = CliRunner()


@pytest.fixture
def docker_on_path(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shutil, "which", lambda command: f"/usr/bin/{command}")


def test_help_hides_the_ci_group(recorder: CommandRecorder):
    result = cli.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert " ci " not in result.output


def test_ci_group_is_still_invokable(recorder: CommandRecorder):
    result = cli.invoke(app, ["ci", "check-ty-ignores"])

    assert result.exit_code == 0
    # The check runs natively (the recorder's tmp repo root has no sources to scan)
    assert recorder.commands == []


def test_docs_diff_compares_against_the_given_base(recorder: CommandRecorder, monkeypatch: pytest.MonkeyPatch):
    compared: list[str] = []
    monkeypatch.setattr(
        docs_diff, "run_docs_diff", lambda base: compared.append(base) or docs_diff.DIFF_FOUND_EXIT_CODE
    )

    result = cli.invoke(app, ["docs", "diff", "--base", "v3.0.0"])

    assert result.exit_code == docs_diff.DIFF_FOUND_EXIT_CODE
    assert compared == ["v3.0.0"]


def test_lint_defaults_to_plain_ruff_check(recorder: CommandRecorder):
    result = cli.invoke(app, ["lint"])

    assert result.exit_code == 0
    assert recorder.commands == [["uv", "run", "ruff", "check", "."]]


def test_lint_fix_uses_unsafe_fixes(recorder: CommandRecorder):
    cli.invoke(app, ["lint", "--fix"])

    assert recorder.commands == [["uv", "run", "ruff", "check", "--fix", "--unsafe-fixes", "."]]


def test_fix_formats_then_lints(recorder: CommandRecorder):
    cli.invoke(app, ["fix"])

    assert recorder.commands == [
        ["uv", "run", "ruff", "format", "."],
        ["uv", "run", "ruff", "check", "--fix", "--unsafe-fixes", "."],
    ]


def test_typecheck_echoes_version_then_covers_root_and_mb(recorder: CommandRecorder, monkeypatch: pytest.MonkeyPatch):
    recorder.captured_outputs["ty version"] = "ty 9.9.9 (abcdef0 2026-07-11)"
    printed: list[str] = []
    monkeypatch.setattr(console, "info", printed.append)

    cli.invoke(app, ["typecheck"])

    assert recorder.commands == [
        ["uv", "run", "ty", "version"],
        ["uv", "run", "ty", "check"],
        ["uv", "run", "ty", "check"],
    ]
    assert recorder.calls[1].cwd is None
    assert recorder.calls[2].cwd is not None
    assert recorder.calls[2].cwd.name == "mb"
    # The captured `ty version` output must reach the console, or CI loses the record of
    # which ty build produced the result even though `ty version` still runs.
    assert "ty 9.9.9 (abcdef0 2026-07-11)" in printed


def test_migrate_down_defaults_to_one_step(recorder: CommandRecorder):
    cli.invoke(app, ["db", "migrate", "down"])

    assert recorder.commands == [
        UV_CACHE_VOLUME_CREATE,
        [*COMPOSE_MIGRATIONS_RUN, "uv", "run", "alembic", "downgrade", "-1"],
    ]


COMPOSE_MIGRATIONS_RUN = ["docker", "compose", "run", "--rm", "migrations-upgrade"]
COMPOSE_POSTGRES_PORT = ["docker", "compose", "port", "postgres", "5432"]
UV_CACHE_VOLUME_CREATE = ["docker", "volume", "create", "mitup-bot-uv-cache"]


def test_migrate_down_accepts_a_step_count(recorder: CommandRecorder):
    cli.invoke(app, ["db", "migrate", "down", "3"])

    assert recorder.commands == [
        UV_CACHE_VOLUME_CREATE,
        [*COMPOSE_MIGRATIONS_RUN, "uv", "run", "alembic", "downgrade", "-3"],
    ]


def test_migrate_up_defaults_to_head(recorder: CommandRecorder):
    cli.invoke(app, ["db", "migrate", "up"])

    assert recorder.commands == [
        UV_CACHE_VOLUME_CREATE,
        [*COMPOSE_MIGRATIONS_RUN, "uv", "run", "alembic", "upgrade", "head"],
    ]


def test_db_port_prints_the_published_port(recorder: CommandRecorder, docker_on_path: None):
    recorder.captured_outputs["compose port postgres 5432"] = "127.0.0.1:55000\n"

    result = cli.invoke(app, ["db", "port"])

    assert result.exit_code == 0
    assert result.output.strip() == "55000"
    assert recorder.commands == [COMPOSE_POSTGRES_PORT]


def test_db_port_ignores_compose_warnings_in_the_captured_output(recorder: CommandRecorder, docker_on_path: None):
    recorder.captured_outputs["compose port postgres 5432"] = "127.0.0.1:55000\nWARN[0000] a compose warning\n"

    result = cli.invoke(app, ["db", "port"])

    assert result.output.strip() == "55000"


def test_db_port_fails_when_postgres_is_not_running(recorder: CommandRecorder, docker_on_path: None):
    recorder.exit_codes["compose port postgres 5432"] = 1
    recorder.captured_outputs["compose port postgres 5432"] = 'service "postgres" is not running'

    result = cli.invoke(app, ["db", "port"])

    assert result.exit_code == 1


def test_db_port_fails_without_docker(recorder: CommandRecorder):
    result = cli.invoke(app, ["db", "port"])

    assert result.exit_code == 1
    assert recorder.commands == []


def test_db_reset_drops_schema_then_migrates(recorder: CommandRecorder):
    cli.invoke(app, ["db", "reset", "--yes"])

    assert recorder.commands == [
        [
            "docker",
            "compose",
            "exec",
            "postgres",
            "psql",
            "-U",
            "mitupbot",
            "-d",
            "mitup",
            "-c",
            "DROP SCHEMA public CASCADE; CREATE SCHEMA public;",
        ],
        UV_CACHE_VOLUME_CREATE,
        [*COMPOSE_MIGRATIONS_RUN, "uv", "run", "alembic", "upgrade", "head"],
    ]


def test_db_reset_without_confirmation_runs_nothing(recorder: CommandRecorder):
    result = cli.invoke(app, ["db", "reset"], input="n\n")

    assert result.exit_code != 0
    assert recorder.commands == []


def test_db_up_waits_for_health(recorder: CommandRecorder):
    cli.invoke(app, ["db", "up"])

    assert recorder.commands == [["docker", "compose", "up", "-d", "--wait", "postgres"]]


@pytest.mark.parametrize("app_command", ["bot", "events"])
def test_host_run_targets_the_postgres_of_this_checkout(
    app_command: str, recorder: CommandRecorder, docker_on_path: None
):
    recorder.captured_outputs["compose port postgres 5432"] = "127.0.0.1:55000\n"

    cli.invoke(app, ["run", app_command])

    assert recorder.calls[-1].extra_env == {"MITUPBOT__DB__URL": "127.0.0.1", "MITUPBOT__DB__PORT": "55000"}


def test_host_run_keeps_the_configured_database_when_postgres_is_not_running(
    recorder: CommandRecorder, docker_on_path: None
):
    recorder.exit_codes["compose port postgres 5432"] = 1

    cli.invoke(app, ["run", "bot"])

    assert recorder.calls[-1].extra_env is None


def test_run_inside_a_container_keeps_the_configured_database(recorder: CommandRecorder):
    cli.invoke(app, ["run", "bot"])

    assert recorder.commands == [["uv", "run", "python", "-m", "mitup_bot.bot_cli", "launch"]]
    assert recorder.calls[-1].extra_env is None


def test_run_bot_debug_uses_debugpy(recorder: CommandRecorder):
    cli.invoke(app, ["run", "bot", "--debug"])

    assert recorder.commands[0][:6] == ["uv", "run", "python", "-Xfrozen_modules=off", "-m", "debugpy"]
    assert recorder.commands[0][-1] == "launch"


def test_run_bot_docker_uses_compose_service(recorder: CommandRecorder):
    cli.invoke(app, ["run", "bot", "--docker"])

    assert recorder.commands == [UV_CACHE_VOLUME_CREATE, ["docker", "compose", "up", "mitup"]]


def test_test_command_forwards_flags_and_passthrough(recorder: CommandRecorder):
    result = cli.invoke(app, ["test", "tests/utils", "--lang", "es_ES", "-k", "menu"])

    assert result.exit_code == 0
    pytest_call = recorder.commands[-1]
    assert pytest_call[:3] == ["uv", "run", "pytest"]
    assert pytest_call[-5:] == ["--lang", "es_ES", "tests/utils", "-k", "menu"]


def test_test_command_composes_db_with_coverage(recorder: CommandRecorder):
    result = cli.invoke(app, ["test", "--cov", "--db"])

    assert result.exit_code == 0
    pytest_call = recorder.commands[-1]
    assert "--db-tests" in pytest_call
    assert pytest_call[pytest_call.index("--dist") : pytest_call.index("--dist") + 2] == ["--dist", "no"]
    assert "--cov=mitup_bot" in pytest_call
    assert "-n" not in pytest_call


def test_location_note_is_none_at_repo_root():
    root = Path("/repo")
    assert runner.location_note(root, root) is None


def test_location_note_is_relative_for_a_subdirectory():
    root = Path("/repo")
    assert runner.location_note(root / "tools" / "mb", root) == "tools/mb"


def test_run_step_reports_success_and_hides_output(recorder: CommandRecorder, capsys: pytest.CaptureFixture[str]):
    console.configure(plain=True)
    recorder.captured_outputs["good-cmd"] = "noisy tool output"

    assert runner.run_step("Good step", ["good-cmd"]) == 0

    captured = capsys.readouterr()
    assert f"{console.GLYPH_PASS} Good step" in captured.out
    assert "noisy tool output" not in captured.out


def test_run_step_dumps_captured_output_on_failure(recorder: CommandRecorder, capsys: pytest.CaptureFixture[str]):
    console.configure(plain=True)
    recorder.exit_codes["bad-cmd"] = 3
    recorder.captured_outputs["bad-cmd"] = "detailed failure log"

    assert runner.run_step("Bad step", ["bad-cmd"]) == 3

    captured = capsys.readouterr()
    assert "detailed failure log" in captured.out
    assert "Bad step failed (exit code 3)" in captured.err
