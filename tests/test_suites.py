"""Every script-style suite in tests/, as pytest sees it.

The suites here are scripts: each checks as it goes and exits non-zero from
main() if anything failed, so they are run one by one in the image.
Importing one under pytest would run its checks at collection and report
nothing, which is why `python_files` points pytest at this file alone and this
file runs each suite as its own process -- the same way CI does, so a suite
that passes here passes there.
"""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SUITES = sorted(p for p in HERE.glob("test_*.py") if p.name != Path(__file__).name)

# Per-invocation controls for a single `sdlc` run -- which checks to skip, which
# images to leave to release, a check's own arguments. A suite sets its own
# fixtures and must compute the same plan whoever runs it, so these must not
# leak in from the caller's environment: `SDLC_SKIP=gatehouse git push` would
# otherwise reach the pytest hook and make test_plan.py assert on a plan with
# gatehouse already dropped. The git mounts are the same: the launcher sets them
# for the repo the gate itself runs in, and a suite plans for its own.
# Stripped from each suite's environment here, where they are spawned.
AMBIENT_RUN_CONTROLS = (
    "SDLC_SKIP",
    "SDLC_SKIP_IMAGES",
    "SDLC_ARGS",
    "SDLC_HOST_GIT_MOUNT",
    "SDLC_HOST_GIT_OBJECTS_MOUNT",
    "SDLC_HOST_GITFILE_MOUNT",
)

# Suites for scripts that run on the Actions runner, not in the image, and the
# runner's tools they need. scripts/self.sh runs these on the host; in the image,
# which has no awk, they are skipped by name rather than failed.
HOST_TOOLS = {"test_release_version.py": ("awk", "bash")}


@pytest.mark.parametrize("suite", SUITES, ids=lambda p: p.name)
def test_suite(suite: Path) -> None:
    missing = [t for t in HOST_TOOLS.get(suite.name, ()) if shutil.which(t) is None]
    if missing:
        pytest.skip(f"runs on the Actions runner; no {', '.join(missing)} here")
    env = {k: v for k, v in os.environ.items() if k not in AMBIENT_RUN_CONTROLS}
    proc = subprocess.run(
        [sys.executable, str(suite)],
        capture_output=True,
        text=True,
        cwd=HERE.parent,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def stranded(source: str) -> list[str]:
    """The suite's test_* functions its main() can never call (a2348).

    A suite runs as a script, so a def after the `if __name__ == "__main__"`
    block is never reached, and one its runner (main() or the gate itself)
    neither finds through globals() nor names is never called. Either way it
    passes CI by not running.
    """
    body = ast.parse(source).body
    gate = next(
        (
            i
            for i, n in enumerate(body)
            if isinstance(n, ast.If) and "__main__" in ast.unparse(n.test)
        ),
        None,
    )
    if gate is None:
        return []
    late = [
        f"{getattr(n, 'name', ast.unparse(n).splitlines()[0])} (after __main__)"
        for n in body[gate + 1 :]
    ]
    runners = [
        body[gate],
        *(n for n in body if isinstance(n, ast.FunctionDef) and n.name == "main"),
    ]
    called = {n.id for r in runners for n in ast.walk(r) if isinstance(n, ast.Name)}
    unnamed = [
        f"{n.name} (not run by main)"
        for n in body[:gate]
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
        and n.name.startswith("test_")
        and "globals" not in called
        and n.name not in called
    ]
    return late + unnamed


@pytest.mark.parametrize("suite", SUITES, ids=lambda p: p.name)
def test_every_test_runs(suite: Path) -> None:
    assert stranded(suite.read_text()) == []


def test_a_stranded_test_is_caught() -> None:
    by_globals = (
        "def main():\n    return [f for n, f in globals().items()]\n"
        "if __name__ == '__main__':\n    main()\n"
        "def test_late():\n    pass\n"
    )
    assert stranded(by_globals) == ["test_late (after __main__)"]
    by_name = (
        "def test_listed():\n    pass\n"
        "def test_forgotten():\n    pass\n"
        "def main():\n    for t in (test_listed,):\n        t()\n"
        "if __name__ == '__main__':\n    main()\n"
    )
    assert stranded(by_name) == ["test_forgotten (not run by main)"]
