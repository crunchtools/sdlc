#!/usr/bin/env python3
"""`sdlc hotfix` (sdlc_jobs/life/hotfix.py) must guard a small change, then open and merge its PR.

Pins the guard (size, files, denied paths, the CHANGELOG, the subject, the agent's item) against a
real git clone, the plan words (`guard`, `changelog`, `deploys`), and the three forge steps
(pr, checks, merged): the pull request's title and trailer, the required checks and Gatehouse
findings, the pinned squash merge, and --resume. The forge is a FakeGitHub, git is a replaced module
attribute, and time is a fake clock; nothing reaches the network. Every name is a reserved example
(crunchtools/demo, example.org).

Run: tests/test_life_hotfix.py   (needs python3 only)
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import types
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fake_github import FakeGitHub

from sdlc_jobs._core import CannotRunError
from sdlc_jobs._github import APP_LOGIN, ApiError
from sdlc_jobs.life import _runner, hotfix, release
from sdlc_jobs.life._runner import RefusedError, Run

REPO = "crunchtools/demo"
R = f"/repos/{REPO}"
MESSAGE = "fix: handle empty config"
BRANCH = "fix/a7-handle-empty-config"
TITLE = f"{MESSAGE} (a7)"
ENTRY = "- handle empty config (a7)"
BODY = f"{MESSAGE}\n\nA hotfix, opened by `sdlc hotfix`.\n\nAshigaru-Item: a7"
ARGV = ["--message", MESSAGE, "--item", "a7"]
REF = f"{REPO}#7"
URL = f"https://github.com/{REPO}/pull/7"
HEAD = "a" * 40  # this clone's HEAD, the branch's head on origin, and the PR's head
MERGE = "c" * 40  # the squash commit
TREE = "1" * 40  # the tree the PR's head and its merge both hold
CHECK = "sdlc / check"
OWNER = "scott"
NORMAL = "use the normal path"

CHANGELOG = "# Changelog\n\n## [Unreleased]\n\n## [1.0.0] - 2026-01-01\n\n### Fixed\n\n- old\n"
WITH_ENTRIES = (
    "# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- pending\n\n## [1.0.0] - 2026-01-01\n\n- old\n"
)


# --- helpers: a real clone for the guard ----------------------------------------------


def scrub_git_env() -> None:
    """Drop the GIT_* variables a git hook sets, so a temporary repo is its own."""
    listed = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, check=False
    ).stdout.split()
    for name in listed:
        os.environ.pop(name, None)


def sh(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def put(root: Path, path: str, text: str | bytes) -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        target.write_bytes(text)
    else:
        target.write_text(text)


def lines(n: int, tag: str = "new") -> str:
    return "".join(f"{tag} {i}\n" for i in range(n))


@contextlib.contextmanager
def clone(changelog: str = CHANGELOG, files: Mapping[str, str] | None = None) -> Iterator[Path]:
    """A clone of a bare origin, on main at origin's head, in the working directory.

    hotfix.REPO_ROOT points at it, so `git` and the guard read it for real.
    """
    scrub_git_env()
    here = Path.cwd()
    saved = hotfix.REPO_ROOT
    with tempfile.TemporaryDirectory() as scratch:
        base = Path(scratch)
        sh(base, "init", "-q", "--bare", "-b", "main", "origin.git")
        work = base / "work"
        work.mkdir()
        sh(work, "init", "-q", "-b", "main")
        sh(work, "config", "user.email", "dev@example.org")
        sh(work, "config", "user.name", "Dev")
        put(work, "CHANGELOG.md", changelog)
        put(work, "app.py", lines(10, "line"))
        put(work, "util.py", lines(5, "util"))
        for path, text in (files or {}).items():
            put(work, path, text)
        sh(work, "add", "-A")
        sh(work, "commit", "-q", "-m", "chore: start")
        sh(work, "remote", "add", "origin", str(base / "origin.git"))
        sh(work, "push", "-q", "-u", "origin", "main")
        sh(work, "remote", "set-head", "origin", "-a")
        hotfix.REPO_ROOT = work
        os.chdir(work)
        try:
            yield work
        finally:
            os.chdir(here)
            hotfix.REPO_ROOT = saved


def ask(*extra: str, message: str | None = MESSAGE, env: Mapping[str, str] | None = None) -> Any:
    """The person's arguments, checked as hotfix does; `env` is what ENV holds meanwhile."""
    argv = ["--message", message] if message is not None else []
    saved = hotfix.ENV
    hotfix.ENV = env or {}
    try:
        return hotfix.asked_of(hotfix.parser().parse_args([*argv, *extra]))
    finally:
        hotfix.ENV = saved


def raises(exc_type: type[BaseException], fn: Callable[[], object], *phrases: str) -> str:
    try:
        fn()
    except exc_type as exc:
        said = str(exc)
    else:
        raise AssertionError(f"{exc_type.__name__} was not raised")
    for phrase in phrases:
        assert phrase in said, f"{phrase!r} not in: {said}"
    return said


def refused(fn: Callable[[], object], *phrases: str) -> str:
    return raises(RefusedError, fn, *phrases)


def cannot(fn: Callable[[], object], *phrases: str) -> str:
    return raises(CannotRunError, fn, *phrases)


def guarded(root: Path, *extra: str, **kw: Any) -> list[Any]:
    return hotfix.guard(ask(*extra, **kw), root)[0]


def no_guard(root: Path, *phrases: str, **kw: Any) -> str:
    """The guard refuses the working tree as a 1 that says to use the normal path."""
    return refused(lambda: guarded(root, **kw), NORMAL, *phrases)


def host(word: str, *argv: str, env: Mapping[str, str] | None = None) -> tuple[int, str, str]:
    """hotfix.host in the current clone: (exit code, stdout, stderr)."""
    saved = hotfix.ENV
    hotfix.ENV = env or {}
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = hotfix.host(word, list(argv))
    finally:
        hotfix.ENV = saved
    return code, out.getvalue(), err.getvalue()


# --- the guard: size, files, denied paths -----------------------------------------------


def test_small_change_passes_the_guard() -> None:
    with clone() as root:
        put(root, "app.py", lines(10, "line") + lines(20))
        found = guarded(root)
        assert [(c.path, c.lines) for c in found] == [("app.py", 20)]


def test_too_many_lines_is_refused() -> None:
    with clone() as root:
        put(root, "app.py", lines(10, "line") + lines(21))
        assert no_guard(root, "at most 20 lines", "this changes 21")


def test_removed_lines_count_too() -> None:
    with clone() as root:
        put(root, "app.py", lines(5, "other"))  # 10 removed + 5 added
        put(root, "util.py", lines(6, "other"))  # 5 removed + 6 added
        assert no_guard(root, "this changes 26")


def test_max_lines_config_raises_the_limit() -> None:
    toml = "[tool.sdlc.hotfix]\nmax-lines = 30\n"
    with clone(files={"pyproject.toml": toml}) as root:
        added = 25
        put(root, "app.py", lines(10, "line") + lines(added))
        assert guarded(root)[0].lines == added


def test_max_lines_config_lowers_the_limit() -> None:
    toml = "[tool.sdlc.hotfix]\nmax-lines = 5\n"
    with clone(files={"sdlc.toml": toml}) as root:
        put(root, "app.py", lines(10, "line") + lines(6))
        assert no_guard(root, "at most 5 lines")


def test_max_lines_above_the_ceiling_cannot_run() -> None:
    toml = "[tool.sdlc.hotfix]\nmax-lines = 51\n"
    with clone(files={"sdlc.toml": toml}) as root:
        put(root, "app.py", lines(10, "line") + lines(1))
        assert cannot(lambda: guarded(root), "max-lines", "1..50")


def test_max_lines_at_the_ceiling_is_accepted() -> None:
    toml = "[tool.sdlc.hotfix]\nmax-lines = 50\n"
    with clone(files={"sdlc.toml": toml}) as root:
        put(root, "app.py", lines(10, "line") + lines(50))
        put(root, "util.py", lines(5, "util"))
        assert sum(c.lines or 0 for c in guarded(root)) == hotfix.CEILING


def test_max_lines_must_be_a_whole_number() -> None:
    for value in ("true", "0", '"20"', "2.5"):
        with clone(files={"sdlc.toml": f"[tool.sdlc.hotfix]\nmax-lines = {value}\n"}) as root:
            put(root, "app.py", lines(10, "line") + lines(1))
            assert cannot(lambda: guarded(root), "max-lines")


def test_unknown_config_key_cannot_run() -> None:
    with clone(files={"sdlc.toml": "[tool.sdlc.hotfix]\nmax-file = 2\n"}) as root:
        put(root, "app.py", lines(10, "line") + lines(1))
        assert cannot(lambda: guarded(root), "max-file")


def test_deny_must_be_a_list_of_globs() -> None:
    with clone(files={"sdlc.toml": '[tool.sdlc.hotfix]\ndeny = "docs/*"\n'}) as root:
        put(root, "app.py", lines(10, "line") + lines(1))
        assert cannot(lambda: guarded(root), "deny is a list")


def test_more_than_three_files_is_refused() -> None:
    with clone() as root:
        for name in ("a.py", "b.py", "c.py", "d.py"):
            put(root, name, "x\n")
        assert no_guard(root, "at most 3 files", "changes 4")


def test_three_files_pass() -> None:
    with clone() as root:
        for name in ("a.py", "b.py", "c.py"):
            put(root, name, "x\n")
        assert len(guarded(root)) == hotfix.MAX_FILES


def test_built_in_denied_paths_are_refused() -> None:
    for path in (
        "uv.lock",
        "pyproject.toml",
        "Containerfile",
        ".github/workflows/x.yml",
        ".sdlc/x",
        ".pre-commit-config.yaml",
        "app/migrations/0001.py",
        "package.json",
        "sdlc.toml",
        "pkg/requirements-dev.txt",
        "deep/dir/Dockerfile.prod",
    ):
        with clone() as root:
            put(root, path, "x\n")
            message = no_guard(root)
            assert path in message, f"{path} not named in {message}"


def test_repo_deny_glob_adds_to_the_list() -> None:
    toml = '[tool.sdlc.hotfix]\ndeny = ["docs/*"]\n'
    with clone(files={"sdlc.toml": toml}) as root:
        put(root, "docs/guide.md", "x\n")
        assert no_guard(root, "docs/guide.md", "[tool.sdlc.hotfix]")
    with clone(files={"sdlc.toml": toml}) as root:
        put(root, "app.py", lines(10, "line") + lines(1))
        assert guarded(root)  # the glob denies docs, not everything


def test_a_change_cannot_loosen_its_own_guard() -> None:
    with clone(files={"sdlc.toml": "[tool.sdlc.hotfix]\nmax-lines = 5\n"}) as root:
        put(root, "sdlc.toml", "[tool.sdlc.hotfix]\nmax-lines = 50\n")
        put(root, "app.py", lines(10, "line") + lines(10))
        assert no_guard(root, "sdlc.toml")


def test_a_large_untracked_file_is_refused_unread() -> None:
    with clone() as root:
        put(root, "blob.txt", "x" * (hotfix.UNTRACKED_MAX_BYTES + 1))
        assert no_guard(root, "blob.txt", "more than a hotfix carries")


def test_untracked_files_past_the_limit_are_not_read() -> None:
    with clone() as root:
        for n in range(hotfix.MAX_FILES + 2):
            put(root, f"n{n}.py", "x\n")
        # The last one is past the limit and would be refused unread if it were read.
        put(root, "zz.txt", "x" * (hotfix.UNTRACKED_MAX_BYTES + 1))
        assert no_guard(root, "at most 3 files")


def test_untracked_file_counts_its_lines() -> None:
    with clone() as root:
        put(root, "new.py", lines(21))
        assert no_guard(root, "this changes 21")
    with clone() as root:
        text = "x\ny"  # no trailing newline: still two lines
        put(root, "new.py", text)
        assert guarded(root)[0].lines == len(text.splitlines())


def test_untracked_files_count_toward_the_file_limit() -> None:
    with clone() as root:
        put(root, "app.py", lines(10, "line") + "x\n")
        for name in ("a.py", "b.py", "c.py"):
            put(root, name, "x\n")
        assert no_guard(root, "changes 4")


def test_a_rename_counts_both_paths() -> None:
    with clone() as root:
        sh(root, "mv", "app.py", "moved.py")
        found = guarded(root)
        assert sorted((c.path, c.lines) for c in found) == [("app.py", 10), ("moved.py", 10)]
        put(root, "moved.py", lines(10, "line") + "x\n")  # one more line tips it over
        assert no_guard(root, "this changes 21")


def test_renaming_into_a_denied_path_is_refused() -> None:
    with clone() as root:
        (root / ".github").mkdir()
        sh(root, "mv", "util.py", ".github/util.py")
        assert no_guard(root, ".github/util.py")


def test_renaming_out_of_a_denied_path_is_refused() -> None:
    with clone(files={"Containerfile": "FROM scratch\n"}) as root:
        sh(root, "mv", "Containerfile", "notes.txt")
        assert no_guard(root, "Containerfile")


def test_binary_file_is_refused() -> None:
    with clone() as root:
        put(root, "logo.png", b"\x89PNG\0\0\0data")
        assert no_guard(root, "binary", "logo.png")


def test_nothing_changed_is_refused() -> None:
    with clone() as root:
        assert refused(lambda: guarded(root), "touches nothing")


def test_not_on_the_default_branch_is_refused() -> None:
    with clone() as root:
        sh(root, "checkout", "-q", "-b", "topic")
        put(root, "app.py", lines(10, "line") + "x\n")
        assert refused(lambda: guarded(root), "starts on main", "on topic")


def test_detached_head_is_refused() -> None:
    with clone() as root:
        sh(root, "checkout", "-q", "--detach")
        put(root, "app.py", lines(10, "line") + "x\n")
        assert refused(lambda: guarded(root), "no branch")


def test_local_commits_ahead_of_origin_are_refused() -> None:
    with clone() as root:
        put(root, "util.py", lines(5, "util") + "more\n")
        sh(root, "commit", "-q", "-am", "fix: earlier")
        put(root, "app.py", lines(10, "line") + "x\n")
        assert refused(lambda: guarded(root), "origin's at", "pull or push")


def test_unreleased_with_entries_is_refused_without_the_flag() -> None:
    with clone(changelog=WITH_ENTRIES) as root:
        put(root, "app.py", lines(10, "line") + "x\n")
        assert refused(
            lambda: guarded(root), "holds 1 entries besides this hotfix's", "--with-unreleased"
        )


def test_with_unreleased_accepts_entries() -> None:
    with clone(changelog=WITH_ENTRIES) as root:
        put(root, "app.py", lines(10, "line") + "x\n")
        assert guarded(root, "--with-unreleased")


def test_pending_fragments_are_refused_without_the_flag() -> None:
    pending = ["changelog.d/a.md", "changelog.d/b.md"]
    said = refused(
        lambda: hotfix.only_ours([], ask(), "HEAD", pending),
        "2 changelog.d fragments besides this hotfix's",
        "--with-unreleased",
    )
    assert "entries" not in said


def test_a_fragment_on_the_branch_is_refused_and_accepted_with_the_flag() -> None:
    with clone() as root:
        put(root, "changelog.d/a2400.md", "Added\n- another change\n")
        sh(root, "add", "changelog.d")
        sh(root, "commit", "-q", "-m", "feat: another change")
        sh(root, "push", "-q")
        put(root, "app.py", lines(10, "line") + "x\n")
        assert refused(lambda: guarded(root), "1 changelog.d fragments", "--with-unreleased")
        assert guarded(root, "--with-unreleased")


def test_changelog_without_unreleased_is_refused() -> None:
    with clone(changelog="# Changelog\n\n## [1.0.0] - 2026-01-01\n\n- old\n") as root:
        put(root, "app.py", lines(10, "line") + "x\n")
        assert refused(lambda: guarded(root), "no `## [Unreleased]`")


def test_a_missing_changelog_is_refused() -> None:
    with clone() as root:
        sh(root, "rm", "-q", "CHANGELOG.md")
        sh(root, "commit", "-q", "-m", "chore: drop it")
        sh(root, "push", "-q")
        put(root, "app.py", lines(10, "line") + "x\n")
        assert refused(lambda: guarded(root), "no `## [Unreleased]`")


# --- the arguments: subject, item, agent --------------------------------------------------


def test_subjects_that_are_not_hotfixes_are_refused() -> None:
    for message in (
        "feat: x",
        "fix!: x",
        "fix(api)!: x",
        "docs: x",
        "fix: x\n\nbody",
        "fix: " + "y" * 96,
        "fix:x",
        "fix: ",
    ):
        assert refused(lambda m=message: ask(message=m), NORMAL, "a feat is not a hotfix")


def test_fix_and_perf_subjects_are_accepted() -> None:
    assert ask(message="fix: x").kind == "fix"
    assert ask(message="perf(db): faster list").kind == "perf"
    assert ask(message="fix: " + "y" * 95).kind == "fix"  # exactly 100 characters


def test_an_agent_without_an_item_is_refused() -> None:
    assert refused(lambda: ask(env={"JOSUI_NAME": "vertex-1"}), "--item aN", "JOSUI_NAME")
    assert ask("--item", "a7", env={"JOSUI_NAME": "vertex-1"}).item == "a7"


def test_a_person_needs_no_item() -> None:
    assert ask().item is None


def test_a_malformed_item_cannot_run() -> None:
    for item in ("7", "A7", "a", "a7x", "ashigaru"):
        assert cannot(lambda i=item: ask("--item", i), "--item wants aN")


def test_no_message_without_resume_cannot_run() -> None:
    assert cannot(lambda: ask(message=None), "--message")
    assert ask("--resume", REF, message=None).resume == REF


def test_main_refuses_an_agent_without_an_item_as_a_one() -> None:
    saved, err = hotfix.ENV, io.StringIO()
    hotfix.ENV = {"JOSUI_NAME": "vertex-1"}
    try:
        with contextlib.redirect_stderr(err):
            assert hotfix.main(["--message", MESSAGE]) == 1
            assert hotfix.main(["--plan", "--message", MESSAGE]) == 1
    finally:
        hotfix.ENV = saved
    assert "REFUSED" in err.getvalue() and "--item aN" in err.getvalue()


def test_main_plan_lists_the_steps() -> None:
    out, saved = io.StringIO(), hotfix.ENV
    hotfix.ENV = {}
    try:
        with contextlib.redirect_stdout(out):
            assert hotfix.main(["--plan", "--message", MESSAGE, "--item", "a7"]) == 0
            assert hotfix.main(["--plan", "--message", MESSAGE, "--until", "pr"]) == 0
    finally:
        hotfix.ENV = saved
    assert out.getvalue().splitlines() == [
        "pr\tgithub",
        "checks\tgithub",
        "merged\tgithub",
        "pr\tgithub",
    ]


def test_main_malformed_item_is_a_two() -> None:
    assert cannot(lambda: hotfix.main(["--message", MESSAGE, "--item", "7"]), "--item wants aN")


# --- the plan words ---------------------------------------------------------------------------


def test_guard_word_prints_the_plan() -> None:
    with clone() as root:
        put(root, "app.py", lines(10, "line") + lines(3))
        put(root, "new.py", "x\n")
        code, out, err = host("guard", "--message", MESSAGE, "--item", "a7")
    assert code == 0, err
    assert out.splitlines() == [
        f"branch\t{BRANCH}",
        f"subject\t{MESSAGE}",
        "trailer\tAshigaru-Item: a7",
        "size\t4 lines in 2 files",
    ]


def test_guard_word_without_an_item_has_no_trailer() -> None:
    with clone() as root:
        put(root, "app.py", lines(10, "line") + "x\n")
        code, out, _ = host("guard", "--message", "perf(db): faster list")
    assert code == 0
    assert out.splitlines()[:2] == ["branch\tfix/faster-list", "subject\tperf(db): faster list"]
    assert "trailer" not in out


def test_guard_word_refusal_is_a_one_on_stderr() -> None:
    with clone() as root:
        put(root, "uv.lock", "x\n")
        code, out, err = host("guard", "--message", MESSAGE)
    assert code == 1 and out == ""
    assert "REFUSED" in err and NORMAL in err


def test_guard_word_refuses_a_bad_subject_as_a_one() -> None:
    with clone() as root:
        put(root, "app.py", lines(10, "line") + "x\n")
        assert host("guard", "--message", "feat: x")[0] == 1


def test_guard_word_refuses_an_agent_without_an_item_as_a_one() -> None:
    with clone() as root:
        put(root, "app.py", lines(10, "line") + "x\n")
        code, _, err = host("guard", "--message", MESSAGE, env={"JOSUI_NAME": "vertex-1"})
    assert code == 1 and "--item aN" in err


def test_guard_word_refuses_resume() -> None:
    with clone():
        assert cannot(lambda: host("guard", "--resume", REF), "--resume")


def test_slug_is_lowercase_words() -> None:
    assert ask("--item", "a7").branch == BRANCH
    assert ask().branch == "fix/handle-empty-config"
    assert ask(message="fix(api): Don't crash on  UTF-8 (again)").branch == (
        "fix/don-t-crash-on-utf-8-again"
    )


def test_slug_truncates_on_a_word_boundary() -> None:
    long = "fix: the quick brown fox jumps over the lazy dog again"
    slug = ask("--item", "a7", message=long).branch.removeprefix("fix/a7-")
    assert slug == "the-quick-brown-fox-jumps-over-the-lazy"
    assert len(slug) <= hotfix.SLUG_MAX


def test_slug_with_no_words_is_hotfix() -> None:
    assert ask("--item", "a7", message="fix: !!!").branch == "fix/a7-hotfix"


def test_one_long_word_is_cut_at_forty() -> None:
    assert ask(message="fix: " + "w" * 60).branch == "fix/" + "w" * 40


def test_changelog_word_creates_the_fixed_subsection() -> None:
    with clone() as root:
        code, _, err = host("changelog", "--message", MESSAGE, "--item", "a7")
        assert code == 0, err
        assert (root / "CHANGELOG.md").read_text() == (
            "# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- handle empty config (a7)\n\n"
            "## [1.0.0] - 2026-01-01\n\n### Fixed\n\n- old\n"
        )


def test_changelog_word_perf_goes_under_changed() -> None:
    with clone() as root:
        host("changelog", "--message", "perf: faster list", "--item", "a7")
        text = (root / "CHANGELOG.md").read_text()
        assert "## [Unreleased]\n\n### Changed\n\n- faster list (a7)\n\n## [1.0.0]" in text


def test_changelog_word_without_an_item_has_no_suffix() -> None:
    with clone() as root:
        host("changelog", "--message", MESSAGE)
        assert "- handle empty config\n" in (root / "CHANGELOG.md").read_text()


def test_changelog_word_prepends_to_an_existing_subsection() -> None:
    with clone(changelog=WITH_ENTRIES) as root:
        host("changelog", "--message", MESSAGE, "--item", "a7", "--with-unreleased")
        assert (root / "CHANGELOG.md").read_text() == (
            "# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n- handle empty config (a7)\n"
            "- pending\n\n## [1.0.0] - 2026-01-01\n\n- old\n"
        )


def test_changelog_word_adds_a_subsection_ahead_of_others() -> None:
    other = (
        "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- thing\n\n"
        "## [1.0.0] - 2026-01-01\n\n- old\n"
    )
    with clone(changelog=other) as root:
        host("changelog", "--message", MESSAGE, "--with-unreleased")
        text = (root / "CHANGELOG.md").read_text()
        assert text.index("### Fixed") < text.index("### Added") < text.index("## [1.0.0]")
        assert text.endswith("## [1.0.0] - 2026-01-01\n\n- old\n")


def test_changelog_word_leaves_the_released_section_alone() -> None:
    with clone() as root:
        before = (root / "CHANGELOG.md").read_text()
        host("changelog", "--message", MESSAGE, "--item", "a7")
        after = (root / "CHANGELOG.md").read_text()
        assert after.endswith(before[before.index("## [1.0.0]") :])


def test_deploys_word_says_yes_or_no() -> None:
    with clone() as root:
        assert host("deploys")[1] == "no\n"
        put(root, "sdlc.toml", '[tool.sdlc.deploy]\nservice = "demo"\n')
        assert host("deploys")[1] == "yes\n"


# --- the forge ------------------------------------------------------------------------------


def pull(number: int = 7, state: str = "open", **over: Any) -> dict[str, Any]:
    """A hotfix PR as `pr` opens it; `over` replaces top-level keys."""
    merged = state == "merged"
    found = {
        "number": number,
        "state": "open" if state == "open" else "closed",
        "merged_at": "2026-12-04T00:00:00Z" if merged else None,
        "merge_commit_sha": MERGE if merged else None,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "title": TITLE,
        "body": BODY,
        "user": {"login": OWNER},
        "head": {"ref": BRANCH, "sha": HEAD, "repo": {"full_name": REPO}},
        "base": {"ref": "main"},
        "draft": False,
        "labels": [],
    }
    return found | over


def head_of(**over: Any) -> dict[str, Any]:
    return {"ref": BRANCH, "sha": HEAD, "repo": {"full_name": REPO}} | over


def check_run(state: str) -> dict[str, Any]:
    """A check run in `state`: "pending", or the conclusion it completed with."""
    pending = state == "pending"
    return {
        "name": CHECK,
        "status": "in_progress" if pending else "completed",
        "conclusion": None if pending else state,
    }


class Forge(FakeGitHub):
    st: dict[str, Any]


def forge(**knobs: Any) -> Forge:
    """A forge with one required check and a branch pushed at HEAD. `api.st` is its state.

    pulls: the pulls list; checks: one list of check runs per ask (the last repeats);
    reviews, comments, commits: the PR's; compare: the default branch against the head;
    merge_status: the PUT merge's refusal, with raced=True when the PR merged anyway;
    merge_tree: the merge commit's tree; branch_head: the pushed branch's sha (None: 404);
    unreleased: the Unreleased entries at the head (and at main once merged), None for no
    CHANGELOG; tags: {tag: compare status of the merge commit against it}.
    """
    st: dict[str, Any] = {
        "pulls": list(knobs.get("pulls", [])),
        "posts": [],
        "merges": [],
        "asked": 0,
    }
    sequence = knobs.get("checks") or [[check_run("success")]]
    quoted = BRANCH.replace("/", "%2F")

    def opened(body: Any) -> dict[str, Any]:
        st["posts"].append(body)
        made = pull(title=body["title"], body=body["body"])
        st["pulls"].append(made)
        return made

    def merge(body: Any) -> dict[str, Any]:
        if knobs.get("raced"):
            st["pulls"][:] = [pull(state="merged")]
        if knobs.get("merge_status"):
            raise ApiError("PUT", f"{R}/pulls/7/merge", knobs["merge_status"], "not mergeable")
        st["merges"].append(body)
        st["pulls"][:] = [pull(state="merged")]
        return {"merged": True}

    def runs(_body: Any) -> dict[str, Any]:
        found = sequence[min(st["asked"], len(sequence) - 1)]
        st["asked"] += 1
        return {"check_runs": found}

    def branch(_body: Any) -> dict[str, Any]:
        sha = knobs.get("branch_head", HEAD)
        if sha is None:
            raise ApiError("GET", f"{R}/branches/{quoted}", 404, "no such branch")
        return {"commit": {"sha": sha}}

    needs = knobs.get("needs", [{"context": CHECK}])
    routes: dict[tuple[str, str], Any] = {
        ("GET", R): {"full_name": REPO, "default_branch": "main"},
        ("GET", f"{R}/branches/{quoted}"): branch,
        ("GET", f"{R}/branches/main"): {"commit": {"sha": HEAD}},
        ("GET", f"{R}/rules/branches/main"): [
            {"type": "required_status_checks", "parameters": {"required_status_checks": needs}}
        ],
        ("GET", f"{R}/pulls"): lambda _b: st["pulls"],
        ("POST", f"{R}/pulls"): opened,
        ("GET", f"{R}/pulls/7"): lambda _b: st["pulls"][0],
        ("GET", f"{R}/pulls/7/reviews"): knobs.get("reviews", []),
        ("GET", f"{R}/pulls/7/comments"): knobs.get("comments", []),
        ("GET", f"{R}/pulls/7/commits"): knobs.get("commits", [{"sha": HEAD}]),
        ("PUT", f"{R}/pulls/7/merge"): merge,
        ("GET", f"{R}/commits/{HEAD}/check-runs"): runs,
        ("GET", f"{R}/commits/{HEAD}/status"): {"statuses": []},
        ("GET", f"{R}/compare/main...{HEAD}"): {"status": knobs.get("compare", "ahead")},
        ("GET", f"{R}/git/commits/{HEAD}"): {"tree": {"sha": TREE}},
        ("GET", f"{R}/git/commits/{MERGE}"): {"tree": {"sha": knobs.get("merge_tree", TREE)}},
        ("GET", f"{R}/contents/CHANGELOG.md"): lambda _b: changelog_content(
            knobs.get("unreleased", [ENTRY])
        ),
        ("GET", f"{R}/tags"): [{"name": t} for t in knobs.get("tags", {})],
    }
    for tag, status in knobs.get("tags", {}).items():
        routes[("GET", f"{R}/compare/{tag}...{MERGE}")] = {"status": status}
    api = Forge(routes)
    api.st = st
    return api


def changelog_content(entries: list[str] | None) -> dict[str, Any]:
    """CHANGELOG.md as GET /contents answers it, Unreleased holding `entries`."""
    if entries is None:
        raise ApiError("GET", f"{R}/contents/CHANGELOG.md", 404, "no such file")
    bullets = "".join(f"{e}\n" for e in entries)
    text = f"# Changelog\n\n## [Unreleased]\n\n### Fixed\n\n{bullets}\n## [1.0.0] - 2026-01-01\n"
    return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}


def fake_git(knobs: Mapping[str, Any]) -> Callable[..., str | None]:
    origin = knobs.get("origin", f"https://github.com/{REPO}.git")
    branch = knobs.get("branch", BRANCH)
    head = knobs.get("head", HEAD)

    def git(*args: str) -> str | None:
        if args == ("remote", "get-url", "origin"):
            return origin + "\n"
        if args == ("rev-parse", "HEAD"):
            return head + "\n"
        if args == ("symbolic-ref", "--quiet", "--short", "HEAD"):
            return branch + "\n"
        return None

    return git


def drive(
    api: FakeGitHub,
    argv: list[str] | None = None,
    *,
    only: str | None = None,
    until: str | None = None,
    **knobs: Any,
) -> tuple[int, str]:
    """Run hotfix's steps (or the one `only`) against the fakes; (exit code, output).

    knobs: origin, branch, head, env. Time is a fake clock that only the waits move.
    """
    argv = list(ARGV) if argv is None else argv
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds

    git = fake_git(knobs)
    fakes = {
        "connect": lambda _run: api,
        "git": git,
        "ENV": knobs.get("env") or {},
        "TIMER": (lambda: now[0], sleep),
        "REPO_ROOT": Path("/nonexistent"),
    }
    saved = {name: getattr(hotfix, name) for name in fakes}
    saved_release_git = release.git
    hotfix._KNOWN.clear()
    out = io.StringIO()
    try:
        for name, value in fakes.items():
            setattr(hotfix, name, value)
        release.git = git
        with tempfile.TemporaryDirectory() as scratch:
            run = Run("hotfix", argv, until=until, out=out, secrets_root=Path(scratch))
            code = _runner.run_steps(run, hotfix.STEPS, only=only)
        return code, out.getvalue()
    finally:
        for name, value in saved.items():
            setattr(hotfix, name, value)
        release.git = saved_release_git
        hotfix._KNOWN.clear()


def expect(outcome: tuple[int, str], code: int, *phrases: str) -> str:
    got, text = outcome
    assert got == code, f"exit {got}, wanted {code}:\n{text}"
    for phrase in phrases:
        assert phrase in text, f"{phrase!r} not in:\n{text}"
    return text


def checks_asked(api: Forge) -> int:
    return len(api.made("GET", f"{R}/commits/{HEAD}/check-runs*"))


def finished_review() -> dict[str, Any]:
    return {
        "id": 10,
        "user": {"login": APP_LOGIN},
        "body": "Gatehouse review of the change",
        "commit_id": HEAD,
        "state": "COMMENTED",
        "html_url": f"{URL}#pullrequestreview-10",
    }


def finding(
    first: str = "**HIGH** (Bug Hunter): config can be empty", **over: Any
) -> dict[str, Any]:
    return {
        "id": 1,
        "user": {"login": APP_LOGIN},
        "in_reply_to_id": None,
        "original_commit_id": HEAD,
        "body": f"{first}\nmore detail",
        "html_url": f"{URL}#discussion_r1",
        "path": "app.py",
        "line": 3,
    } | over


def reply(body: str, who: str = OWNER, association: str = "OWNER") -> dict[str, Any]:
    return {
        "id": 2,
        "user": {"login": who},
        "in_reply_to_id": 1,
        "author_association": association,
        "body": body,
    }


# --- pr ------------------------------------------------------------------------------------------


def test_pr_opens_the_pull_request() -> None:
    api = forge()
    assert expect(drive(api, only="pr"), 0, "== pr", f"hotfix PR: {URL}")
    (post,) = api.st["posts"]
    assert post["title"] == TITLE and post["head"] == BRANCH and post["base"] == "main"
    assert post["body"].endswith("Ashigaru-Item: a7")
    assert api.made("POST", f"{R}/pulls*")[0][1] == f"{R}/pulls"


def test_pr_without_an_item_has_no_suffix_or_trailer() -> None:
    api = forge()
    branch = "fix/handle-empty-config"
    api.routes[("GET", f"{R}/branches/fix%2Fhandle-empty-config")] = {"commit": {"sha": HEAD}}
    assert expect(drive(api, ["--message", MESSAGE], only="pr", branch=branch), 0)
    (post,) = api.st["posts"]
    assert post["title"] == MESSAGE and "Ashigaru-Item" not in post["body"]


def test_until_pr_stops_after_the_pull_request() -> None:
    api = forge()
    assert expect(drive(api, [*ARGV, "--until", "pr"], until="pr"), 0, "stopped after pr")
    assert len(api.st["posts"]) == 1
    assert checks_asked(api) == 0 and api.made("PUT") == []


def test_pr_refuses_a_branch_that_already_has_a_pull_request() -> None:
    for state in ("open", "closed", "merged"):
        api = forge(pulls=[pull(state=state)])
        assert expect(drive(api, only="pr"), 1, "already has", REF, "--resume")
        assert api.made("POST") == []


def test_pr_ignores_a_pull_request_from_a_fork_of_the_same_branch_name() -> None:
    fork = pull(head=head_of(repo={"full_name": "someone/demo"}))
    assert expect(drive(forge(pulls=[fork]), only="pr"), 0, "hotfix PR")


def test_pr_refuses_when_origin_has_another_head() -> None:
    api = forge(branch_head="f" * 40)
    assert expect(drive(api, only="pr"), 1, "not this clone's HEAD", "push it through the hook")
    assert api.made("POST") == []


def test_pr_refuses_when_the_branch_is_not_pushed() -> None:
    api = forge(branch_head=None)
    assert expect(drive(api, only="pr"), 1, "not this clone's HEAD")
    assert api.made("POST") == []


def test_pr_refuses_a_clone_on_another_branch() -> None:
    api = forge()
    assert expect(
        drive(api, only="pr", branch="fix/other"), 1, "this clone is on fix/other", BRANCH
    )
    assert api.made("POST") == []


def test_pr_with_a_foreign_origin_cannot_run() -> None:
    assert expect(
        drive(forge(), only="pr", origin="https://gitlab.example.org/crunchtools/demo"), 2, "origin"
    )


# --- checks --------------------------------------------------------------------------------------


def test_checks_wait_for_the_required_check() -> None:
    api = forge(
        pulls=[pull()],
        checks=[[check_run("pending")], [check_run("pending")], [check_run("success")]],
    )
    assert expect(drive(api, only="checks"), 0, "every required check passed on aaaaaaaaaaaa")
    assert checks_asked(api) == len(["pending", "pending", "success"])


def test_checks_a_failed_required_check_is_a_one_naming_it() -> None:
    api = forge(pulls=[pull()], checks=[[check_run("failure")]])
    assert expect(drive(api, only="checks"), 1, "required checks failed", CHECK, URL)


def test_checks_never_green_is_a_two() -> None:
    api = forge(pulls=[pull()], checks=[[check_run("pending")]])
    assert expect(drive(api, only="checks"), 2, "waited 3600s", "required checks")


def test_checks_with_nothing_required_is_a_one() -> None:
    api = forge(pulls=[pull()], needs=[])
    assert expect(drive(api, only="checks"), 1, "requires no checks")


def test_checks_a_skipped_required_check_passes() -> None:
    api = forge(pulls=[pull()], checks=[[check_run("skipped")]])
    assert expect(drive(api, only="checks"), 0)


def test_checks_unanswered_finding_is_a_one_even_while_checks_are_pending() -> None:
    api = forge(
        pulls=[pull()],
        reviews=[finished_review()],
        comments=[finding()],
        checks=[[check_run("pending")]],
    )
    text = expect(
        drive(api, only="checks"),
        1,
        "1 finding(s) with no answer",
        "**HIGH** (Bug Hunter): config can be empty",
        f"{URL}#discussion_r1",
        "--resume",
    )
    assert "more detail" not in text
    assert checks_asked(api) == 0  # it did not wait for the checks to learn it


def test_checks_finding_answered_fixed_in_by_the_owner_does_not_stop() -> None:
    api = forge(
        pulls=[pull()],
        reviews=[finished_review()],
        comments=[finding(), reply(f"Fixed in {HEAD[:7]}")],
    )
    assert expect(drive(api, only="checks"), 0)


def test_checks_answer_by_a_stranger_does_not_count() -> None:
    api = forge(
        pulls=[pull()],
        reviews=[finished_review()],
        comments=[finding(), reply(f"Fixed in {HEAD[:7]}", who="rando", association="NONE")],
    )
    assert expect(drive(api, only="checks"), 1, "no answer")


def test_checks_answer_naming_a_commit_not_on_the_pr_does_not_count() -> None:
    api = forge(
        pulls=[pull()],
        reviews=[finished_review()],
        comments=[finding(), reply("Fixed in " + "e" * 7)],
    )
    assert expect(drive(api, only="checks"), 1, "no answer")


def test_checks_not_a_bug_with_a_reason_answers() -> None:
    api = forge(
        pulls=[pull()],
        reviews=[finished_review()],
        comments=[finding(), reply("not a bug: the loader never yields an empty config")],
    )
    assert expect(drive(api, only="checks"), 0)


def test_checks_low_from_a_non_required_agent_does_not_stop() -> None:
    api = forge(
        pulls=[pull()],
        reviews=[finished_review()],
        comments=[finding("**LOW** (Style Nit): rename this")],
    )
    assert expect(drive(api, only="checks"), 0)


def test_checks_low_from_bug_hunter_does_stop() -> None:
    api = forge(
        pulls=[pull()],
        reviews=[finished_review()],
        comments=[finding("**LOW** (Bug Hunter): off by one")],
    )
    assert expect(drive(api, only="checks"), 1, "**LOW** (Bug Hunter): off by one")


def test_checks_finding_on_an_orphaned_commit_is_dropped_once_head_was_read() -> None:
    api = forge(
        pulls=[pull()],
        reviews=[finished_review()],
        comments=[finding(original_commit_id="9" * 40)],
    )
    assert expect(drive(api, only="checks"), 0)


def test_checks_on_a_merged_pull_do_not_wait() -> None:
    api = forge(pulls=[pull(state="merged")], checks=[[check_run("failure")]])
    assert expect(drive(api, [*ARGV, "--resume", REF], only="checks"), 0, "== checks: already done")
    assert checks_asked(api) == 0


# --- merged --------------------------------------------------------------------------------------


def test_merged_squashes_pinned_to_the_head() -> None:
    api = forge(pulls=[pull()])
    text = expect(drive(api, only="merged"), 0, "== merged", f"merged {REF} at aaaaaaaaaaaa")
    assert api.st["merges"] == [{"merge_method": "squash", "sha": HEAD}]
    assert json.loads(text.strip().splitlines()[-1]) == {"commit": MERGE, "pr": REF}


def test_merged_waits_for_the_checks_first() -> None:
    api = forge(pulls=[pull()], checks=[[check_run("pending")], [check_run("success")]])
    assert expect(drive(api, only="merged"), 0)
    assert checks_asked(api) == len(["pending", "success"])
    assert len(api.st["merges"]) == 1


def test_merged_refuses_a_draft() -> None:
    api = forge(pulls=[pull(draft=True)])
    assert expect(drive(api, only="merged"), 1, "is a draft")
    assert api.made("PUT") == []


def test_merged_refuses_needs_human() -> None:
    api = forge(pulls=[pull(labels=[{"name": "needs-human"}])])
    assert expect(drive(api, only="merged"), 1, "flagged needs-human")
    assert api.made("PUT") == []


def test_merged_refuses_changes_requested() -> None:
    review = {"user": {"login": "reviewer"}, "state": "CHANGES_REQUESTED"}
    api = forge(pulls=[pull()], reviews=[review])
    assert expect(drive(api, only="merged"), 1, "changes requested by reviewer")
    assert api.made("PUT") == []


def test_merged_changes_requested_then_approved_is_not_refused() -> None:
    reviews = [
        {"user": {"login": "reviewer"}, "state": "CHANGES_REQUESTED"},
        {"user": {"login": "reviewer"}, "state": "APPROVED"},
    ]
    assert expect(drive(forge(pulls=[pull()], reviews=reviews), only="merged"), 0)


def test_merged_refuses_when_the_default_branch_moved() -> None:
    api = forge(pulls=[pull()], compare="diverged")
    assert expect(drive(api, only="merged"), 1, "main moved after the hotfix branched")
    assert api.made("PUT") == []


def test_merged_identical_to_the_default_branch_is_fine() -> None:
    assert expect(drive(forge(pulls=[pull()], compare="identical"), only="merged"), 0)


def test_merged_accepts_a_refusal_when_the_pull_merged_anyway() -> None:
    api = forge(pulls=[pull()], merge_status=405, raced=True)
    assert expect(drive(api, only="merged"), 0, f"{REF} was already merged", f"merged {REF}")


def test_merged_refusal_of_an_unmerged_pull_is_a_one() -> None:
    for status in (405, 409):
        api = forge(pulls=[pull()], merge_status=status)
        assert expect(drive(api, only="merged"), 1, "GitHub would not merge", "aaaaaaaaaaaa")


def test_merged_tree_other_than_the_heads_is_a_one() -> None:
    api = forge(pulls=[pull()], merge_tree="2" * 40)
    assert expect(drive(api, only="merged"), 1, "whose tree is not the one whose checks passed")


def test_merged_failed_check_does_not_merge() -> None:
    api = forge(pulls=[pull()], checks=[[check_run("failure")]])
    assert expect(drive(api, only="merged"), 1, "required checks failed")
    assert api.made("PUT") == []


def test_full_run_opens_waits_and_merges() -> None:
    api = forge(checks=[[check_run("pending")], [check_run("success")]])
    text = expect(drive(api), 0, "== pr", "== checks", "== merged", "hotfix PR:")
    assert api.st["merges"] == [{"merge_method": "squash", "sha": HEAD}]
    assert json.loads(text.strip().splitlines()[-1])["pr"] == REF


# --- resume and adoption -----------------------------------------------------------------------


def resume(*extra: str) -> list[str]:
    return [*ARGV, "--resume", REF, *extra]


def test_resume_of_an_open_pull_skips_pr_and_runs_the_rest() -> None:
    api = forge(pulls=[pull()])
    text = expect(
        drive(api, resume(), branch="main"), 0, "== pr: already done", "== checks", "== merged"
    )
    assert "== checks: already done" not in text
    assert api.made("POST") == [] and len(api.st["merges"]) == 1


def test_resume_of_a_merged_pull_is_all_done() -> None:
    api = forge(pulls=[pull(state="merged")])
    text = expect(
        drive(api, resume()),
        0,
        "== pr: already done",
        "== checks: already done",
        "== merged: already done",
    )
    assert api.made("PUT") == [] and checks_asked(api) == 0
    assert "STOPPED" not in text


def test_resume_of_a_merge_of_another_tree_is_a_one() -> None:
    api = forge(pulls=[pull(state="merged")], merge_tree="2" * 40)
    assert expect(
        drive(api, resume()), 1, "whose tree is not the one whose checks passed", "STOPPED"
    )


def test_resume_needs_no_message() -> None:
    api = forge(pulls=[pull(state="merged")])
    assert expect(drive(api, ["--item", "a7", "--resume", REF]), 0, "== merged: already done")


def test_resume_without_the_item_does_not_carry_on_an_items_pull() -> None:
    # The title's branch without the item is not the branch it is on.
    api = forge(pulls=[pull()])
    assert expect(drive(api, ["--resume", REF]), 1, "its title's branch", "STOPPED at pr")


def test_resume_without_an_item_carries_on_a_pull_filed_without_one() -> None:
    plain = pull(
        title=MESSAGE,
        head=head_of(ref="fix/handle-empty-config"),
        body=f"{MESSAGE}\n\nA hotfix, opened by `sdlc hotfix`.",
    )
    assert expect(drive(forge(pulls=[plain]), ["--resume", REF], only="pr"), 0, "already done")


def test_resume_of_a_pull_in_another_repo_is_a_two() -> None:
    api = forge(pulls=[pull()])
    assert expect(
        drive(api, [*ARGV, "--resume", "crunchtools/other#7"]), 2, "crunchtools/other", REPO
    )


def test_resume_malformed_is_a_two() -> None:
    assert expect(
        drive(forge(pulls=[pull()]), [*ARGV, "--resume", "crunchtools/demo7"]), 2, "owner/repo#N"
    )


def test_resume_refuses_what_a_hotfix_would_not_have_opened() -> None:
    cases = {
        "comes from another repo": pull(head=head_of(repo={"full_name": "someone/demo"})),
        "is not on a fix/ branch": pull(head=head_of(ref="feature/x")),
        "is into 'develop', not main": pull(base={"ref": "develop"}),
        "was closed unmerged": pull(state="closed"),
        "is not filed under a7": pull(title="fix: handle empty config"),
        "is not filed under a7 ": pull(
            body=f"{MESSAGE}\n\nA hotfix, opened by `sdlc hotfix`.\n\nAshigaru-Item: a8"
        ),
        "was not opened by sdlc hotfix": pull(body=f"{MESSAGE}\n\nAshigaru-Item: a7"),
        "its title's branch": pull(head=head_of(ref="fix/a7-something-else")),
        "title is not a hotfix's": pull(title="feat: handle empty config (a7)"),
    }
    for phrase, found in cases.items():
        assert expect(drive(forge(pulls=[found]), resume()), 1, phrase.strip(), "STOPPED at pr")


def test_resume_item_must_match_the_pulls() -> None:
    api = forge(pulls=[pull()])
    assert expect(
        drive(api, ["--message", MESSAGE, "--item", "a8", "--resume", REF]),
        1,
        "is not filed under a8",
    )


def test_without_resume_a_pull_with_another_head_is_not_adopted() -> None:
    other = pull(head=head_of(sha="d" * 40))
    for step in ("checks", "merged"):
        api = forge(pulls=[other])
        assert expect(drive(api, only=step), 1, "is not this clone's HEAD", "--resume")
        assert api.made("PUT") == []


def test_without_resume_two_pulls_on_the_branch_are_ambiguous() -> None:
    api = forge(pulls=[pull(), pull(number=8)])
    assert expect(drive(api, only="checks"), 2, "has 2 pull requests", "--resume")


def test_without_resume_no_pull_on_the_branch_is_a_two() -> None:
    assert expect(drive(forge(), only="checks"), 2, "has 0 pull requests")


def test_without_resume_a_merged_pull_on_this_head_is_done() -> None:
    api = forge(pulls=[pull(state="merged")])
    assert expect(drive(api, only="merged"), 0, "== merged: already done")


# --- the second seat's review: each failed before its fix ----------------------------


def test_an_untracked_link_is_refused_unread() -> None:
    # A link to /dev/zero stats as 0 bytes through the link, and reading it never ends.
    with clone() as root:
        os.symlink("/dev/zero", root / "zero")
        assert no_guard(root, "zero", "not a regular file")


def test_an_untracked_fifo_is_never_read() -> None:
    # git lists no FIFO as untracked, so the guard sees nothing to read: it ends, and refuses.
    with clone() as root:
        os.mkfifo(root / "pipe")
        assert refused(lambda: guarded(root), "touches nothing")


def test_a_submodule_pointer_is_refused() -> None:
    with clone() as root:
        sh(root, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendor/lib")
        sh(root, "commit", "-q", "-m", "chore: vendor")
        sh(root, "push", "-q", "origin", "main")
        sh(root, "update-index", "--cacheinfo", f"160000,{'2' * 40},vendor/lib")
        assert no_guard(root, "vendor/lib", "submodule")


def hotfix_branch(root: Path, body: str, *entries: str) -> None:
    """This hotfix's branch, as a refused hook leaves it once fixed and committed by hand."""
    sh(root, "checkout", "-q", "-b", "fix/handle-empty-config")
    put(root, "app.py", body)
    text = (root / "CHANGELOG.md").read_text()
    for line in entries or ("- handle empty config",):
        text = text.replace("## [Unreleased]\n", f"## [Unreleased]\n\n### Fixed\n\n{line}\n", 1)
    put(root, "CHANGELOG.md", text)
    sh(root, "add", "-A")
    sh(root, "commit", "-q", "-m", MESSAGE)


def test_the_hotfixs_own_branch_starts_at_the_pr() -> None:
    with clone() as root:
        hotfix_branch(root, lines(10, "line") + "fixed\n")
        code, out, err = host("guard", "--message", MESSAGE)
        assert code == 0, err
        assert "start\tpr" in out
        assert "branch\tfix/handle-empty-config" in out


def test_the_hotfixs_own_branch_is_judged_as_the_first_time() -> None:
    with clone() as root:
        hotfix_branch(root, lines(10, "line") + lines(30))
        assert no_guard(root, "at most 20 lines")


def test_the_hotfixs_own_branch_with_uncommitted_work_is_refused() -> None:
    with clone() as root:
        hotfix_branch(root, lines(10, "line") + "fixed\n")
        put(root, "util.py", "changed\n")
        assert refused(lambda: guarded(root), "uncommitted")


def test_the_hotfixs_own_branch_with_another_entry_is_refused() -> None:
    with clone() as root:
        hotfix_branch(root, lines(10, "line") + "fixed\n", "- handle empty config", "- other")
        assert refused(lambda: guarded(root), "1 entries besides")


def test_merged_refuses_a_head_whose_unreleased_holds_another_entry() -> None:
    api = forge(pulls=[pull()], unreleased=[ENTRY, "- a feature someone else merged (a9)"])
    assert expect(drive(api, only="merged"), 1, "1 entries besides", "--with-unreleased")
    assert api.made("PUT") == []


def test_merged_ships_another_entry_only_when_asked() -> None:
    api = forge(pulls=[pull()], unreleased=[ENTRY, "- a feature someone else merged (a9)"])
    assert expect(drive(api, [*ARGV, "--with-unreleased"], only="merged"), 0, "merged")


def test_resume_of_a_pull_a_release_already_shipped_is_refused() -> None:
    for status in ("behind", "identical"):
        api = forge(pulls=[pull(state="merged")], tags={"v1.2.3": status})
        assert expect(drive(api, resume()), 1, "merged before v1.2.3", "shipped it")


def test_resume_of_a_pull_merged_since_the_last_release_is_done() -> None:
    api = forge(pulls=[pull(state="merged")], tags={"v1.2.3": "ahead"})
    assert expect(drive(api, resume()), 0, "== merged: already done")


def test_resume_of_a_merged_pull_refuses_others_waiting_in_unreleased() -> None:
    api = forge(pulls=[pull(state="merged")], unreleased=[ENTRY, "- someone else's (a9)"])
    assert expect(drive(api, resume()), 1, "main, where the release cuts", "1 entries besides")


def test_merged_refuses_a_head_with_no_changelog() -> None:
    api = forge(pulls=[pull()], unreleased=None)
    assert expect(drive(api, only="merged"), 1, "has no `## [Unreleased]`")
    assert api.made("PUT") == []


def test_merged_cannot_run_on_a_changelog_it_cannot_read() -> None:
    api = forge(pulls=[pull()])
    api.routes[("GET", f"{R}/contents/CHANGELOG.md")] = {"encoding": "none", "content": None}
    assert expect(drive(api, only="merged"), 2, "in a shape sdlc cannot read")
    assert api.made("PUT") == []


def main() -> int:
    tests = {
        n: f
        for n, f in globals().items()
        if n.startswith("test_") and isinstance(f, types.FunctionType)
    }
    failed = 0
    for name, fn in tests.items():
        try:
            fn()
        except Exception as exc:
            failed += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
        else:
            print(f"ok   {name}")
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
