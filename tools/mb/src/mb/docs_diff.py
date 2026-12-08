"""Compare the rendered docs site of the working tree against the site built from a base commit.

The base commit is built in a temporary git worktree with its own uv.lock and its own virtual
environment, so a dependency bump shows up as a difference in the rendered HTML and CSS.
`mb ci comment-docs-diff` posts the result as one MR note that later runs update in place.
"""

import difflib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import httpx

from . import ci_env, console, gitlab_client, runner

MARKER = "<!-- mb:docs-diff -->"
DIFF_FILE_NAME = "docs-diff.txt"
DIFF_FOUND_EXIT_CODE = 3
COMMENT_FAILED_EXIT_CODE = 4
BASE_SHA_ENV_VAR = "CI_MERGE_REQUEST_DIFF_BASE_SHA"
COMMENT_ENV_VARS = ("CI_API_V4_URL", "CI_PROJECT_ID", "CI_MERGE_REQUEST_IID")
COMPARED_SUFFIXES = frozenset({".html", ".css"})
MAX_COMMENT_DIFF_LINES = 400
MAX_LISTED_FILES = 10
# Theme bundles carry a content hash in their name (bundle.d31f0ffa.min.js); dropping it pairs the
# base and current copies of a bundle and keeps every page that links one from differing.
HASHED_ASSET_RE = re.compile(r"\.[0-9a-f]{8}(\.min\.(?:css|js))")
GENERATOR_VERSION_RE = re.compile(r'(<meta name="generator" content="[a-z]+)-[^"]*"')

SiteSnapshot = dict[str, list[str]]


@dataclass(frozen=True)
class SiteDiff:
    changed: list[str]
    added: list[str]
    removed: list[str]
    unified: list[str]

    @property
    def is_empty(self) -> bool:
        return not (self.changed or self.added or self.removed)

    @property
    def summary(self) -> str:
        return f"{len(self.changed)} changed, {len(self.added)} added, {len(self.removed)} removed"


def normalized_lines(text: str, suffix: str) -> list[str]:
    """The file's lines without content hashes, the generator version and whitespace-only lines.

    Minified CSS is split after every rule so a changed declaration diffs as one short line.
    """
    text = GENERATOR_VERSION_RE.sub(r'\1"', HASHED_ASSET_RE.sub(r"\1", text))
    if suffix == ".css":
        text = text.replace("}", "}\n")
    return [line.rstrip() for line in text.splitlines() if line.strip()]


def site_snapshot(site: Path) -> SiteSnapshot:
    """The normalized lines of every HTML and CSS file under *site*, keyed by normalized path."""
    return {
        HASHED_ASSET_RE.sub(r"\1", path.relative_to(site).as_posix()): normalized_lines(
            path.read_text(encoding="utf-8"), path.suffix
        )
        for path in sorted(site.rglob("*"))
        if path.suffix in COMPARED_SUFFIXES and path.is_file()
    }


def site_diff(base: SiteSnapshot, current: SiteSnapshot) -> SiteDiff:
    unified: list[str] = []
    for path in sorted(base.keys() | current.keys()):
        base_lines, current_lines = base.get(path), current.get(path)
        if base_lines == current_lines:
            continue
        unified.extend(
            difflib.unified_diff(
                base_lines or [],
                current_lines or [],
                fromfile="/dev/null" if base_lines is None else f"a/{path}",
                tofile="/dev/null" if current_lines is None else f"b/{path}",
                lineterm="",
            )
        )
    return SiteDiff(
        changed=sorted(path for path in base.keys() & current.keys() if base[path] != current[path]),
        added=sorted(current.keys() - base.keys()),
        removed=sorted(base.keys() - current.keys()),
        unified=unified,
    )


def build_site(checkout: Path, extra_env: dict[str, str]) -> int:
    return runner.run_command(["uv", "run", "mb", "docs", "build"], cwd=checkout, extra_env=extra_env)


def base_snapshot(base_ref: str, root: Path) -> SiteSnapshot | None:
    """Build *base_ref* in a temporary worktree and environment; None when its build fails.

    The ref is fetched first when the clone lacks it, as a shallow CI clone usually does.
    """
    if subprocess.run(["git", "cat-file", "-e", f"{base_ref}^{{commit}}"], cwd=root, capture_output=True).returncode:
        subprocess.run(["git", "fetch", "--quiet", "--depth=1", "origin", base_ref], cwd=root, check=True)
    with tempfile.TemporaryDirectory(prefix="mb-docs-diff-") as scratch:
        checkout = Path(scratch) / "checkout"
        venv = str(Path(scratch) / "venv")
        subprocess.run(["git", "worktree", "add", "--quiet", "--detach", str(checkout), base_ref], cwd=root, check=True)
        try:
            exit_code = build_site(checkout, {"UV_FROZEN": "1", "UV_PROJECT_ENVIRONMENT": venv, "VIRTUAL_ENV": venv})
            return site_snapshot(checkout / "site") if exit_code == 0 else None
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(checkout)], cwd=root, check=False)


def compare_with(base_ref: str) -> SiteDiff | None:
    """Diff the working tree's site against *base_ref*'s; None when a build fails."""
    root = runner.repo_root()
    console.step(f"Building the docs at {base_ref}")
    try:
        base = base_snapshot(base_ref, root)
    except subprocess.CalledProcessError as error:
        console.error(f"git failed with exit code {error.returncode}.")
        return None
    if base is None:
        console.error(f"The docs build at {base_ref} failed.")
        return None
    console.step("Building the docs of the working tree")
    if build_site(root, {"UV_FROZEN": "1"}) != 0:
        console.error("The docs build of the working tree failed.")
        return None
    return site_diff(base, site_snapshot(root / "site"))


def record(diff: SiteDiff, base_ref: str):
    """Write the full diff next to the site and print the summary."""
    (runner.repo_root() / DIFF_FILE_NAME).write_text("".join(f"{line}\n" for line in diff.unified), encoding="utf-8")
    if diff.is_empty:
        console.success(f"The rendered HTML and CSS match {base_ref}.")
    else:
        console.warn(
            f"The rendered HTML and CSS differ from {base_ref}: {diff.summary}. Full diff in {DIFF_FILE_NAME}."
        )


def run_docs_diff(base_ref: str) -> int:
    diff = compare_with(base_ref)
    if diff is None:
        return 1
    record(diff, base_ref)
    return 0 if diff.is_empty else DIFF_FOUND_EXIT_CODE


def file_list(label: str, paths: list[str]) -> str:
    shown = ", ".join(f"`{path}`" for path in paths[:MAX_LISTED_FILES])
    hidden = len(paths) - MAX_LISTED_FILES
    return f"- **{label} ({len(paths)}):** {shown}" + (f" and {hidden} more" if hidden > 0 else "")


def render_comment(diff: SiteDiff, full_diff_url: str | None) -> str:
    if diff.is_empty:
        return f"{MARKER}\n### 📄 Docs snapshot\n\nThe rendered HTML and CSS match the diff base."
    lists = [
        file_list(label, paths)
        for label, paths in (("Changed", diff.changed), ("Added", diff.added), ("Removed", diff.removed))
        if paths
    ]
    shown = diff.unified[:MAX_COMMENT_DIFF_LINES]
    longest_backtick_run = max((len(run) for run in re.findall("`+", "\n".join(shown))), default=0)
    fence = "`" * max(3, longest_backtick_run + 1)
    title = f"Diff ({len(diff.unified)} lines)"
    if len(shown) < len(diff.unified):
        title = f"Diff (first {len(shown)} of {len(diff.unified)} lines)"
    link = f"\n\n[Full diff]({full_diff_url})" if full_diff_url else ""
    return (
        f"{MARKER}\n### 📄 Docs snapshot ({diff.summary})\n\n"
        "The rendered HTML and CSS differ from the diff base.\n\n"
        + "\n".join(lists)
        + f"{link}\n\n<details><summary>{title}</summary>\n\n{fence}diff\n"
        + "\n".join(shown)
        + f"\n{fence}\n\n</details>"
    )


def comment_docs_diff() -> int:
    base_sha = os.environ.get(BASE_SHA_ENV_VAR, "")
    if not base_sha:
        console.error(
            f"Missing environment variable {BASE_SHA_ENV_VAR}; this command runs in a merge request pipeline."
        )
        return 1
    diff = compare_with(base_sha)
    if diff is None:
        return 1
    record(diff, base_sha)
    exit_code = 0 if diff.is_empty else DIFF_FOUND_EXIT_CODE
    environment = ci_env.ci_environment(COMMENT_ENV_VARS)
    if environment is None:
        return COMMENT_FAILED_EXIT_CODE
    job_url = os.environ.get("CI_JOB_URL")
    try:
        ci_env.api_from(environment).upsert_merge_request_note(
            environment["CI_PROJECT_ID"],
            environment["CI_MERGE_REQUEST_IID"],
            MARKER,
            render_comment(diff, f"{job_url}/artifacts/file/{DIFF_FILE_NAME}" if job_url else None),
        )
    except httpx.HTTPError as error:
        console.error(f"GitLab API error: {gitlab_client.describe_error(error)}")
        return COMMENT_FAILED_EXIT_CODE
    console.success("Docs snapshot comment updated.")
    return exit_code
