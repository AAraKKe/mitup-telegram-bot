import subprocess
from pathlib import Path

import httpx
import pytest
from command_recording import CommandRecorder

from mb import console, docs_diff, gitlab_client

API_V4_URL = "https://gitlab.example/api/v4"
PROJECT_ID = "724481"
MR_IID = "42"
BASE_SHA = "abc123def456"
JOB_URL = "https://gitlab.example/meetupbot/mitup/-/jobs/99"
NOTES_URL = f"{API_V4_URL}/projects/{PROJECT_ID}/merge_requests/{MR_IID}/notes"

FULL_ENV = {
    "MITUP_GITLAB_API_TOKEN": "glpat-SECRETVALUE",
    "CI_API_V4_URL": API_V4_URL,
    "CI_PROJECT_ID": PROJECT_ID,
    "CI_MERGE_REQUEST_IID": MR_IID,
    "CI_MERGE_REQUEST_DIFF_BASE_SHA": BASE_SHA,
    "CI_JOB_URL": JOB_URL,
}

PAGE = """<html>
  <head>
    <meta name="generator" content="zensical-0.0.74">
    <link rel="stylesheet" href="../assets/stylesheets/modern/main.4ab2de0c.min.css">

  </head>
  <body><p>Hello</p>   \n  </body>
</html>
"""

SAMPLE_DIFF = docs_diff.SiteDiff(
    changed=["index.html"],
    added=["new/index.html"],
    removed=[],
    unified=["--- a/index.html", "+++ b/index.html", "@@ -1 +1 @@", "-<p>Old</p>", "+<p>New</p>"],
)
EMPTY_DIFF = docs_diff.SiteDiff(changed=[], added=[], removed=[], unified=[])


@pytest.fixture(autouse=True)
def plain_console(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("COLUMNS", "200")
    console.configure(plain=True)


def set_ci_env(monkeypatch: pytest.MonkeyPatch, **overrides: str | None):
    for name, value in {**FULL_ENV, **overrides}.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def combined(capsys: pytest.CaptureFixture[str]) -> str:
    captured = capsys.readouterr()
    return captured.out + captured.err


def write_site(site: Path, files: dict[str, str]):
    for relative_path, content in files.items():
        path = site / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


# --- normalization ---


def test_normalized_lines_drop_build_noise_from_html():
    assert docs_diff.normalized_lines(PAGE, ".html") == [
        "<html>",
        "  <head>",
        '    <meta name="generator" content="zensical">',
        '    <link rel="stylesheet" href="../assets/stylesheets/modern/main.min.css">',
        "  </head>",
        "  <body><p>Hello</p>",
        "  </body>",
        "</html>",
    ]


def test_normalized_lines_split_minified_css_after_every_rule():
    css = ".a{color:red}.b{color:blue}@media print{.c{display:none}}"

    assert docs_diff.normalized_lines(css, ".css") == [
        ".a{color:red}",
        ".b{color:blue}",
        "@media print{.c{display:none}",
        "}",
    ]


def test_normalized_lines_keep_braces_of_html_inline():
    assert docs_diff.normalized_lines("<script>if(a){b()}c()</script>", ".html") == ["<script>if(a){b()}c()</script>"]


def test_site_snapshot_keys_html_and_css_by_unhashed_path(tmp_path: Path):
    write_site(
        tmp_path,
        {
            "index.html": "<p>Home</p>",
            "assets/stylesheets/modern/main.4ab2de0c.min.css": ".a{color:red}",
            "assets/stylesheets/main.css": ".b{color:blue}",
            "assets/javascripts/bundle.d31f0ffa.min.js": "console.log(1)",
            "sitemap.xml": "<urlset/>",
        },
    )

    assert docs_diff.site_snapshot(tmp_path) == {
        "index.html": ["<p>Home</p>"],
        "assets/stylesheets/modern/main.min.css": [".a{color:red}"],
        "assets/stylesheets/main.css": [".b{color:blue}"],
    }


def test_builds_differing_only_in_noise_have_an_empty_diff(tmp_path: Path):
    write_site(tmp_path / "base", {"index.html": PAGE, "assets/main.11111111.min.css": ".a{color:red}"})
    current_page = PAGE.replace("zensical-0.0.74", "zensical-0.1.4").replace("4ab2de0c", "5cb9f1ba") + "\n\n"
    write_site(tmp_path / "current", {"index.html": current_page, "assets/main.22222222.min.css": ".a{color:red}"})

    diff = docs_diff.site_diff(
        docs_diff.site_snapshot(tmp_path / "base"), docs_diff.site_snapshot(tmp_path / "current")
    )

    assert diff == EMPTY_DIFF
    assert diff.is_empty


# --- diff ---


def test_site_diff_sorts_changed_added_and_removed_files():
    base = {"index.html": ["<p>Old</p>"], "gone.html": ["<p>Bye</p>"], "same.css": [".a{}"]}
    current = {"index.html": ["<p>New</p>"], "new.html": ["<p>Hi</p>"], "same.css": [".a{}"]}

    diff = docs_diff.site_diff(base, current)

    assert (diff.changed, diff.added, diff.removed) == (["index.html"], ["new.html"], ["gone.html"])
    assert diff.summary == "1 changed, 1 added, 1 removed"
    assert diff.unified == [
        "--- a/gone.html",
        "+++ /dev/null",
        "@@ -1 +0,0 @@",
        "-<p>Bye</p>",
        "--- a/index.html",
        "+++ b/index.html",
        "@@ -1 +1 @@",
        "-<p>Old</p>",
        "+<p>New</p>",
        "--- /dev/null",
        "+++ b/new.html",
        "@@ -0,0 +1 @@",
        "+<p>Hi</p>",
    ]


# --- rendering ---


def test_render_comment_without_differences_says_so():
    body = docs_diff.render_comment(EMPTY_DIFF, full_diff_url=None)

    assert body.startswith(docs_diff.MARKER)
    assert "match the diff base" in body


def test_render_comment_summarizes_and_embeds_the_diff():
    body = docs_diff.render_comment(SAMPLE_DIFF, full_diff_url=f"{JOB_URL}/artifacts/file/docs-diff.txt")

    assert body.startswith(f"{docs_diff.MARKER}\n### 📄 Docs snapshot (1 changed, 1 added, 0 removed)")
    assert "- **Changed (1):** `index.html`" in body
    assert "- **Added (1):** `new/index.html`" in body
    assert "Removed" not in body
    assert f"[Full diff]({JOB_URL}/artifacts/file/docs-diff.txt)" in body
    assert "<details><summary>Diff (5 lines)</summary>\n\n```diff\n--- a/index.html\n" in body
    assert body.endswith("+<p>New</p>\n```\n\n</details>")


def test_render_comment_truncates_long_diffs_and_file_lists():
    paths = [f"page{index:02}.html" for index in range(docs_diff.MAX_LISTED_FILES + 2)]
    unified = [f"+line {index}" for index in range(docs_diff.MAX_COMMENT_DIFF_LINES + 5)]
    diff = docs_diff.SiteDiff(changed=paths, added=[], removed=[], unified=unified)

    body = docs_diff.render_comment(diff, full_diff_url=None)

    assert "`page09.html` and 2 more" in body
    assert "`page10.html`" not in body
    assert f"Diff (first {docs_diff.MAX_COMMENT_DIFF_LINES} of {len(unified)} lines)" in body
    assert f"+line {docs_diff.MAX_COMMENT_DIFF_LINES}\n" not in body
    assert "[Full diff]" not in body


def test_render_comment_fence_outlasts_backticks_in_the_diff():
    diff = docs_diff.SiteDiff(changed=["a.html"], added=[], removed=[], unified=["+<p>````</p>"])

    body = docs_diff.render_comment(diff, full_diff_url=None)

    assert "`````diff\n+<p>````</p>\n`````" in body


# --- building ---


class FakeGit:
    """Records git invocations; `worktree add` lays down the base site the build would produce."""

    def __init__(self, has_commit: bool, base_files: dict[str, str]):
        self.has_commit = has_commit
        self.base_files = base_files
        self.commands: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        self.commands.append(args)
        if args[1] == "cat-file":
            return subprocess.CompletedProcess(args, 0 if self.has_commit else 128)
        if args[1:3] == ["worktree", "add"]:
            write_site(Path(args[-2]) / "site", self.base_files)
        return subprocess.CompletedProcess(args, 0)


def test_base_snapshot_builds_in_its_own_worktree_and_environment(
    monkeypatch: pytest.MonkeyPatch, recorder: CommandRecorder, tmp_path: Path
):
    git = FakeGit(has_commit=False, base_files={"index.html": "<p>Base</p>"})
    monkeypatch.setattr(docs_diff.subprocess, "run", git)

    snapshot = docs_diff.base_snapshot(BASE_SHA, tmp_path)

    assert snapshot == {"index.html": ["<p>Base</p>"]}
    checkout = Path(git.commands[2][-2])
    assert git.commands == [
        ["git", "cat-file", "-e", f"{BASE_SHA}^{{commit}}"],
        ["git", "fetch", "--quiet", "--depth=1", "origin", BASE_SHA],
        ["git", "worktree", "add", "--quiet", "--detach", str(checkout), BASE_SHA],
        ["git", "worktree", "remove", "--force", str(checkout)],
    ]
    [build] = recorder.calls
    assert build.args == ["uv", "run", "mb", "docs", "build"]
    assert build.cwd == checkout
    assert build.extra_env is not None
    assert build.extra_env["UV_PROJECT_ENVIRONMENT"] == build.extra_env["VIRTUAL_ENV"]
    assert Path(build.extra_env["UV_PROJECT_ENVIRONMENT"]).parent == checkout.parent
    assert not checkout.parent.exists()


def test_base_snapshot_skips_the_fetch_for_a_known_commit_and_reports_a_failed_build(
    monkeypatch: pytest.MonkeyPatch, recorder: CommandRecorder, tmp_path: Path
):
    git = FakeGit(has_commit=True, base_files={})
    monkeypatch.setattr(docs_diff.subprocess, "run", git)
    recorder.exit_codes["docs build"] = 1

    assert docs_diff.base_snapshot("origin/main", tmp_path) is None
    assert [command[1] for command in git.commands] == ["cat-file", "worktree", "worktree"]


def test_compare_with_diffs_the_working_tree_against_the_base(
    monkeypatch: pytest.MonkeyPatch, recorder: CommandRecorder, tmp_path: Path
):
    monkeypatch.setattr(docs_diff, "base_snapshot", lambda base_ref, root: {"index.html": ["<p>Old</p>"]})
    write_site(tmp_path / "site", {"index.html": "<p>New</p>"})

    diff = docs_diff.compare_with("origin/main")

    assert diff is not None
    assert diff.changed == ["index.html"]
    assert [(call.args, call.cwd) for call in recorder.calls] == [(["uv", "run", "mb", "docs", "build"], tmp_path)]


@pytest.mark.parametrize(
    ("base", "working_tree_exit_code", "expected_error"),
    [
        (None, 0, "The docs build at origin/main failed."),
        ({}, 1, "The docs build of the working tree failed."),
    ],
)
def test_compare_with_reports_a_failed_build(
    monkeypatch: pytest.MonkeyPatch,
    recorder: CommandRecorder,
    capsys: pytest.CaptureFixture[str],
    base: docs_diff.SiteSnapshot | None,
    working_tree_exit_code: int,
    expected_error: str,
):
    monkeypatch.setattr(docs_diff, "base_snapshot", lambda base_ref, root: base)
    recorder.exit_codes["docs build"] = working_tree_exit_code

    assert docs_diff.compare_with("origin/main") is None
    assert expected_error in combined(capsys)


def test_compare_with_reports_a_git_failure(
    monkeypatch: pytest.MonkeyPatch, recorder: CommandRecorder, capsys: pytest.CaptureFixture[str]
):
    def failing_git(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(returncode=128, cmd=args)

    monkeypatch.setattr(docs_diff.subprocess, "run", failing_git)

    assert docs_diff.compare_with(BASE_SHA) is None
    assert "git failed with exit code 128" in combined(capsys)


@pytest.mark.parametrize(
    ("diff", "expected_exit_code", "expected_file"),
    [
        (EMPTY_DIFF, 0, ""),
        (SAMPLE_DIFF, docs_diff.DIFF_FOUND_EXIT_CODE, "\n".join(SAMPLE_DIFF.unified) + "\n"),
        (None, 1, None),
    ],
)
def test_run_docs_diff_writes_the_full_diff_and_maps_the_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    recorder: CommandRecorder,
    tmp_path: Path,
    diff: docs_diff.SiteDiff | None,
    expected_exit_code: int,
    expected_file: str | None,
):
    monkeypatch.setattr(docs_diff, "compare_with", lambda base_ref: diff)

    assert docs_diff.run_docs_diff("origin/main") == expected_exit_code

    diff_file = tmp_path / docs_diff.DIFF_FILE_NAME
    assert (diff_file.read_text() if diff_file.exists() else None) == expected_file


# --- comment_docs_diff ---


class NotesApi:
    """Serves an empty notes list and records the note that gets created."""

    def __init__(self):
        self.body: str | None = None

    def get(self, url: str, *, params: dict[str, int], headers: dict[str, str], timeout: float) -> httpx.Response:
        return httpx.Response(200, json=[], request=httpx.Request("GET", url))

    def post(self, url: str, *, json: dict[str, str], headers: dict[str, str], timeout: float) -> httpx.Response:
        assert url == NOTES_URL
        self.body = json["body"]
        return httpx.Response(201, json={}, request=httpx.Request("POST", url))


def install_notes_api(monkeypatch: pytest.MonkeyPatch) -> NotesApi:
    api = NotesApi()
    monkeypatch.setattr(gitlab_client.httpx, "get", api.get)
    monkeypatch.setattr(gitlab_client.httpx, "post", api.post)
    return api


@pytest.mark.parametrize(
    ("diff", "expected_exit_code", "expected_text"),
    [
        (EMPTY_DIFF, 0, "match the diff base"),
        (SAMPLE_DIFF, docs_diff.DIFF_FOUND_EXIT_CODE, f"[Full diff]({JOB_URL}/artifacts/file/docs-diff.txt)"),
    ],
)
def test_comment_docs_diff_posts_the_comment(
    monkeypatch: pytest.MonkeyPatch,
    recorder: CommandRecorder,
    diff: docs_diff.SiteDiff,
    expected_exit_code: int,
    expected_text: str,
):
    set_ci_env(monkeypatch)
    compared: list[str] = []
    monkeypatch.setattr(docs_diff, "compare_with", lambda base_ref: compared.append(base_ref) or diff)
    api = install_notes_api(monkeypatch)

    assert docs_diff.comment_docs_diff() == expected_exit_code

    assert compared == [BASE_SHA]
    assert api.body is not None
    assert api.body.startswith(docs_diff.MARKER)
    assert expected_text in api.body


def test_comment_docs_diff_requires_the_diff_base(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    set_ci_env(monkeypatch, CI_MERGE_REQUEST_DIFF_BASE_SHA=None)

    assert docs_diff.comment_docs_diff() == 1
    assert "CI_MERGE_REQUEST_DIFF_BASE_SHA" in combined(capsys)


def test_comment_docs_diff_fails_when_a_build_fails(monkeypatch: pytest.MonkeyPatch, recorder: CommandRecorder):
    set_ci_env(monkeypatch)
    monkeypatch.setattr(docs_diff, "compare_with", lambda base_ref: None)

    assert docs_diff.comment_docs_diff() == 1


def test_comment_docs_diff_warns_without_the_api_token(
    monkeypatch: pytest.MonkeyPatch, recorder: CommandRecorder, capsys: pytest.CaptureFixture[str], tmp_path: Path
):
    set_ci_env(monkeypatch, MITUP_GITLAB_API_TOKEN=None)
    monkeypatch.setattr(docs_diff, "compare_with", lambda base_ref: SAMPLE_DIFF)

    assert docs_diff.comment_docs_diff() == docs_diff.COMMENT_FAILED_EXIT_CODE
    assert "MITUP_GITLAB_API_TOKEN" in combined(capsys)
    assert (tmp_path / docs_diff.DIFF_FILE_NAME).exists()


def test_comment_docs_diff_warns_on_api_failure(
    monkeypatch: pytest.MonkeyPatch, recorder: CommandRecorder, capsys: pytest.CaptureFixture[str]
):
    set_ci_env(monkeypatch)
    monkeypatch.setattr(docs_diff, "compare_with", lambda base_ref: EMPTY_DIFF)

    def failing_get(url: str, **kwargs: object) -> httpx.Response:
        return httpx.Response(403, json={}, request=httpx.Request("GET", url))

    monkeypatch.setattr(gitlab_client.httpx, "get", failing_get)

    assert docs_diff.comment_docs_diff() == docs_diff.COMMENT_FAILED_EXIT_CODE
    assert "GitLab API error: HTTPStatusError (HTTP 403)" in combined(capsys)
