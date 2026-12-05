#!/usr/bin/env python3
"""Changelog fragments across a release, in a real git repository (a2408).

Two pull requests cut from the same commit each add a changelog.d fragment. One
squash-merges, a release compiles it, then the other squash-merges: in either
order git merges both without a conflict, the release never touched the second
one's file, and the next release compiles it under its own version. This is
the case that, with entries in CHANGELOG.md, landed the late one under the
released heading (acquacotta#309, ashigaru#394). A repo with no changelog.d
releases exactly as it did.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from fake_github import check, finish

from sdlc_jobs._bump import release_edits

ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}
LOG = "# Changelog\n\n## [Unreleased]\n\n## [1.0.0] - 2026-11-01\n\n- first\n"
PYPROJECT = '[project]\nname = "x"\nversion = "1.0.0"\n'
PRS = {
    "a": ("changelog.d/a.md", "Fixed\n- the late squash lands where it belongs\n"),
    "b": ("changelog.d/b.md", "Added\n- fragments\n"),
}


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=repo, env=ENV, capture_output=True, text=True, check=False
    )


def commit(repo: Path, files: dict[str, str], message: str) -> None:
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def repo_with(files: dict[str, str]) -> Path:
    repo = Path(tempfile.mkdtemp(prefix="fragments-"))
    git(repo, "init", "-q", "-b", "main")
    commit(repo, files, "init")
    return repo


def release(repo: Path, version: str, day: str) -> dict[str, str | None]:
    """The release commit on main, made as `write` makes it: release_edits on the tree."""
    paths = git(repo, "ls-files").stdout.splitlines()
    edits = release_edits(lambda p: git(repo, "show", f"HEAD:{p}").stdout, version, day, paths)
    for path, text in edits.items():
        if text is None:
            git(repo, "rm", "-q", path)
        else:
            (repo / path).write_text(text)
    git(repo, "commit", "-q", "-am", f"chore(release): {version}")
    return edits


def squash(repo: Path, branch: str) -> bool:
    """Squash-merge `branch` into main as GitHub does; whether it merged with no conflict."""
    merged = git(repo, "merge", "--squash", branch).returncode == 0
    return merged and git(repo, "commit", "-q", "-m", f"squash {branch}").returncode == 0


def section(log: str, version: str) -> str:
    """The body under `## [version]`, up to the next `## `."""
    after = log.split(f"## [{version}]", 1)[1]
    return after.split("\n## ", 1)[0]


for first, late in (("a", "b"), ("b", "a")):
    repo = repo_with(
        {"pyproject.toml": PYPROJECT, "CHANGELOG.md": LOG, "changelog.d/README.md": "How.\n"}
    )
    for name, (path, text) in PRS.items():
        git(repo, "checkout", "-q", "-b", name, "main")
        commit(repo, {path: text, f"{name}.txt": name}, f"pr {name}")
    git(repo, "checkout", "-q", "main")
    order = f"{first} then {late}"

    check(f"{order}: the first squash merges", squash(repo, first))
    edits = release(repo, "1.1.0", "2026-12-05")
    check(f"{order}: the release deletes the fragment", edits.get(PRS[first][0], "") is None)
    check(f"{order}: and only that one", PRS[late][0] not in edits, sorted(edits))
    log = (repo / "CHANGELOG.md").read_text()
    check(
        f"{order}: 1.1.0 holds the first PR's entry",
        PRS[first][1].split("\n", 1)[1].strip() in section(log, "1.1.0"),
        log,
    )
    check(f"{order}: changelog.d keeps its README", (repo / "changelog.d/README.md").is_file())

    check(f"{order}: the late squash, cut before the release, merges cleanly", squash(repo, late))
    check(
        f"{order}: and leaves CHANGELOG.md as the release wrote it",
        (repo / "CHANGELOG.md").read_text() == log,
    )
    check(f"{order}: its fragment is waiting", (repo / PRS[late][0]).is_file())

    release(repo, "1.2.0", "2026-12-06")
    log = (repo / "CHANGELOG.md").read_text()
    late_entry = PRS[late][1].split("\n", 1)[1].strip()
    check(f"{order}: 1.2.0 holds the late PR's entry", late_entry in section(log, "1.2.0"), log)
    check(f"{order}: 1.1.0 does not", late_entry not in section(log, "1.1.0"), log)
    check(
        f"{order}: no fragment is left",
        git(repo, "ls-files", "changelog.d").stdout.split() == ["changelog.d/README.md"],
    )

legacy = {
    "pyproject.toml": PYPROJECT,
    "CHANGELOG.md": LOG.replace("\n\n## [1.0", "\n\n- y\n\n## [1.0"),
}
repo = repo_with(legacy)
paths = git(repo, "ls-files").stdout.splitlines()
check(
    "legacy: a repo with no changelog.d releases exactly as it did",
    release_edits(legacy.get, "1.1.0", "2026-12-05", paths)
    == release_edits(legacy.get, "1.1.0", "2026-12-05"),
)

if __name__ == "__main__":
    sys.exit(finish())
