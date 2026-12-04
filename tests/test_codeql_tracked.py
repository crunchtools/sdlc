#!/usr/bin/env python3
"""CodeQL extracts the files git tracks, never what the repo ignores.

a2371: `--source-root=.` took a gitignored 2.9 GB `build/uvcache` into
trentina's database, and the analysis crawled at 2 of 55 queries for ten
minutes. CI's checkout never has that directory, so neither may the local
database. The image's `codeql` builds a real database and its source
archive is read back, so this proves what CodeQL extracted, not just
what was copied. Without codeql on PATH the suite exits 2.

Run: tests/test_codeql_tracked.py   (needs the image: python3, PyYAML, git and codeql)
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

# Loaded by path, as in test_codeql_globs.py: `sdlc` has no .py extension.
_SPEC = importlib.util.spec_from_loader(
    "sdlc_under_test",
    importlib.machinery.SourceFileLoader(
        "sdlc_under_test", str(Path(__file__).resolve().parent.parent / "sdlc")
    ),
)
assert _SPEC is not None and _SPEC.loader is not None
_SDLC = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_SDLC)

GIT = [
    "git",
    "-c",
    "user.name=t",
    "-c",
    "user.email=t@example.com",
    "-c",
    "init.defaultBranch=main",
]


def check(ok: bool, what: str) -> bool:
    print(f"{'ok  ' if ok else 'FAIL'} {what}")
    return ok


def make_repo(root: Path) -> None:
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "app.py").write_text("def main():\n    return 1\n")
    (root / ".gitignore").write_text("build/\n")
    subprocess.run([*GIT, "init", "-q"], cwd=root, check=True)
    subprocess.run([*GIT, "add", "."], cwd=root, check=True)
    subprocess.run([*GIT, "commit", "-qm", "init"], cwd=root, check=True)
    # Written after the commit, the way a build cache appears in a worktree.
    (root / "build" / "uvcache").mkdir(parents=True)
    (root / "build" / "uvcache" / "leak.py").write_text("import os\nos.system(input())\n")
    (root / "scratch.py").write_text("x = 1\n")
    (root / "pkg" / "app.py").write_text("def main():\n    return 2\n")


def export(tmp: Path) -> tuple[bool, Path]:
    ok = True
    repo = tmp / "repo"
    make_repo(repo)
    _SDLC.REPO = repo
    db = tmp / "cache" / "codeql" / "repo"
    db.parent.mkdir(parents=True)
    src = _SDLC.codeql_source_root(db)
    ok &= check(src == db.parent / "repo.src", "the tracked files are copied beside the database")
    ok &= check(not (src / "build").exists(), "a gitignored directory is not copied")
    ok &= check(not (src / "scratch.py").exists(), "an untracked file is not copied")
    ok &= check(
        (src / "pkg" / "app.py").read_text() == "def main():\n    return 2\n",
        "a tracked file is copied as the worktree has it",
    )
    # A second run starts from an empty copy: nothing the last one copied lingers.
    (src / "stale.py").write_text("x = 1\n")
    _SDLC.codeql_source_root(db)
    ok &= check(not (src / "stale.py").exists(), "the previous copy is cleared")
    return ok, src


def database(tmp: Path, src: Path) -> bool:
    db = tmp / "db"
    proc = subprocess.run(
        ["codeql", "database", "create", str(db), "--language=python", f"--source-root={src}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if not check(proc.returncode == 0, "codeql builds a database from the copy"):
        print(proc.stdout[-2000:], proc.stderr[-2000:])
        return False
    with zipfile.ZipFile(db / "src.zip") as z:
        names = z.namelist()
    ok = check(any(n.endswith("pkg/app.py") for n in names), "the tracked module is extracted")
    ok &= check(not any("/build/" in n for n in names), "the gitignored module is not extracted")
    return ok


def not_a_checkout(tmp: Path) -> bool:
    plain = tmp / "plain"
    plain.mkdir()
    (plain / "a.py").write_text("x = 1\n")
    _SDLC.REPO = plain
    # GIT_CEILING_DIRECTORIES stops git finding a checkout above the temp dir.
    os.environ["GIT_CEILING_DIRECTORIES"] = str(tmp)
    src = _SDLC.codeql_source_root(tmp / "cache2" / "codeql" / "plain")
    return check(src == plain, "a tree git cannot list is extracted whole, as before")


def main() -> int:
    saved_env, saved_repo = dict(os.environ), _SDLC.REPO
    try:
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            ok, src = export(tmp)
            ok &= database(tmp, src)
            ok &= not_a_checkout(tmp)
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        _SDLC.REPO = saved_repo
    print("codeql tracked PASSED" if ok else "codeql tracked FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    # The image carries codeql; without it the database check cannot run,
    # which is a 2, never a pass.
    if shutil.which("codeql") is None:
        print("codeql tracked CANNOT RUN: no codeql on PATH")
        sys.exit(2)
    sys.exit(main())
