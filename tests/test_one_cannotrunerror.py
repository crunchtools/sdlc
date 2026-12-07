#!/usr/bin/env python3
"""One CannotRunError: sdlc_jobs._core's is sdlc_jobs._github's, so ApiError is one.

Each module defined its own, and ApiError subclassed only _github's, so a check
written against _core's (the lifecycle runner's `_verdict`, run_job's re-raise,
`sdlc <command>`'s handler) took a GitHub error for a crash and named its type
(a2455). Both import paths now give the same class; this holds the runner to it.

Run: tests/test_one_cannotrunerror.py   (needs python3 only)
"""

from __future__ import annotations

import io
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sdlc_jobs import _core, _github
from sdlc_jobs._core import CANNOT_RUN
from sdlc_jobs.life import _runner
from sdlc_jobs.life._runner import Run, Step


def test_both_import_paths_are_one_class() -> None:
    assert _core.CannotRunError is _github.CannotRunError


def test_an_api_error_is_a_cannot_run_error() -> None:
    err = _github.ApiError("GET", "/repos/crunchtools/demo", 502, "Bad Gateway")
    assert isinstance(err, _core.CannotRunError)


def test_the_runner_takes_an_api_error_as_could_not_run() -> None:
    def fails(_run: Run) -> None:
        raise _github.ApiError("GET", "/repos/crunchtools/demo", 502, "Bad Gateway")

    out = io.StringIO()
    with tempfile.TemporaryDirectory() as scratch:
        run = Run("release", [], out=out, secrets_root=Path(scratch))
        code = _runner.run_steps(run, [Step("read", fails)])
    text = out.getvalue()
    assert code == CANNOT_RUN, f"exit {code}:\n{text}"
    assert "COULD NOT RUN: GET /repos/crunchtools/demo: HTTP 502: Bad Gateway" in text, text
    assert "ApiError" not in text, f"named as a crash:\n{text}"


def main() -> int:
    tests: list[Callable[[], None]] = [v for k, v in globals().items() if k.startswith("test_")]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"ok   {test.__name__}")
        except Exception as exc:
            failed += 1
            print(f"FAIL {test.__name__}: {type(exc).__name__}: {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
