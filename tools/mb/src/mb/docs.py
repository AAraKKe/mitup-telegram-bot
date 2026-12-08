from typing import Annotated

import typer

from . import docs_diff, docs_ops, runner

app = typer.Typer(no_args_is_help=True, help="Documentation site.")


@app.command()
def serve():
    """Serve the docs locally with live reload."""
    raise typer.Exit(runner.uv("zensical", "serve"))


@app.command()
def build():
    """Build the static docs site."""
    raise typer.Exit(runner.uv("zensical", "build"))


@app.command()
def diff(
    base: Annotated[str, typer.Option("--base", help="The commit or ref to compare against.")] = "origin/main",
):
    """Diff the rendered HTML and CSS of the working tree's docs site against a base commit's.

    The full diff is written to docs-diff.txt.
    """
    raise typer.Exit(docs_diff.run_docs_diff(base))


@app.command()
def publish():
    """Sync the built docs site to S3 and invalidate the CloudFront cache."""
    docs_ops.publish_docs()
