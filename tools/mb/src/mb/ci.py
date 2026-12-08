from pathlib import Path
from typing import Annotated

import typer

from . import (
    changelog_check,
    commit_check,
    docs_diff,
    import_isolation,
    language_matrix,
    lock_check,
    lock_diff,
    runner,
    ty_ignores,
)

app = typer.Typer(no_args_is_help=True, help="CI checks (normally run by the pipeline).")


@app.command("check-commit")
def check_commit(
    commit_msg_file: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, help="Path to the commit message file.")
    ],
):
    """Validate commit message format and replace the type prefix with its emoji."""
    config_path = runner.repo_root() / "commits_check_config.yaml"
    raise typer.Exit(commit_check.check_commit_file(commit_msg_file, config_path))


@app.command("check-lock")
def check_lock():
    """Fail if uv.lock is out of date with any workspace pyproject.toml."""
    raise typer.Exit(lock_check.run_check(runner.repo_root()))


@app.command("check-changelog")
def check_changelog():
    """Validate the changelog fragments and require one named after the running merge request."""
    raise typer.Exit(changelog_check.run_check(runner.repo_root()))


@app.command("comment-lock-diff")
def comment_lock_diff():
    """Post or update the MR comment summarizing uv.lock package changes, transitive included."""
    raise typer.Exit(lock_diff.comment_lock_diff())


@app.command("comment-docs-diff")
def comment_docs_diff():
    """Diff the rendered docs site against the MR's diff base and post or update the MR comment."""
    raise typer.Exit(docs_diff.comment_docs_diff())


@app.command("check-ty-ignores")
def check_ty_ignores():
    """Validate that every ty suppression carries a GitHub issue URL, and flag closed issues."""
    raise typer.Exit(ty_ignores.run_check(runner.repo_root()))


@app.command("check-languages")
def check_languages():
    """Validate the CI language matrix against the supported languages."""
    raise typer.Exit(language_matrix.run_check(runner.repo_root()))


@app.command("check-import-isolation")
def check_import_isolation():
    """Prove each workspace library imports with only its own declared dependencies."""
    raise typer.Exit(import_isolation.run_check(runner.repo_root()))
