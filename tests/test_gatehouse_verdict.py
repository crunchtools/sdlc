#!/usr/bin/env python3
"""Local Gatehouse fails on what CI's gate would hold a pull request for.

Gatehouse exits non-zero only on a finding every sample blocked on, while the
fleet's gate (sdlc_jobs/gate.py `_required`) makes a pull request answer every
CRITICAL, HIGH and MEDIUM finding it posts, and the LOWs of Bug Hunter and
Security Scan. A push that passed with one of those left CI to find it.

Run: tests/test_gatehouse_verdict.py   (needs nothing but python3)
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import tempfile
from pathlib import Path

# `sdlc` has no .py extension, so it is loaded by path rather than imported by
# name. Safe to import: its entry point is behind `if __name__ == "__main__"`.
_SPEC = importlib.util.spec_from_loader(
    "sdlc_under_test",
    importlib.machinery.SourceFileLoader(
        "sdlc_under_test", str(Path(__file__).resolve().parent.parent / "sdlc")
    ),
)
assert _SPEC is not None and _SPEC.loader is not None
_SDLC = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_SDLC)
required = _SDLC.ci_required_findings

CASES = [
    ("a high from any agent", "general", "high", True),
    ("a medium from an advisory agent", "performance", "medium", True),
    ("a critical", "consistency", "critical", True),
    ("a Bug Hunter low", "bugs", "low", True),
    ("a Security Scan low", "security", "low", True),
    ("an advisory low", "performance", "low", False),
    ("a general low", "general", "low", False),
]


COPY_SECTION = (
    "diff --git a/.sdlc/bin/sdlc b/.sdlc/bin/sdlc\n--- a/.sdlc/bin/sdlc\n"
    "+++ b/.sdlc/bin/sdlc\n@@ -1 +1 @@\n-old\n+new\n"
)
OTHER_SECTION = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n"
SHIPPED = (Path(__file__).resolve().parent.parent / "bin" / "sdlc-bootstrap").read_bytes()


def shipped_copy_ok() -> bool:
    """`without_shipped_copy` cuts the copy's section only when REPO's copy is the shipped one."""
    other = OTHER_SECTION.encode()
    both = (OTHER_SECTION + COPY_SECTION).encode()
    cases = [
        ("an identical copy drops its section", SHIPPED, both, other),
        ("an identical copy and nothing else", SHIPPED, COPY_SECTION.encode(), b""),
        ("a diff without the section is unchanged", SHIPPED, other, other),
        ("a differing copy keeps its section", SHIPPED + b"# edited\n", both, both),
        ("no copy on disk keeps the section", None, both, both),
    ]
    ok = True
    for label, on_disk, diff, want in cases:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            if on_disk is not None:
                (repo / ".sdlc" / "bin").mkdir(parents=True)
                (repo / ".sdlc" / "bin" / "sdlc").write_bytes(on_disk)
            saved, _SDLC.REPO = _SDLC.REPO, repo
            try:
                got = _SDLC.without_shipped_copy(diff)
            finally:
                _SDLC.REPO = saved
        if got != want:
            print(f"FAIL {label}: got {got!r}")
            ok = False
    return ok


def passthrough_ok() -> bool:
    """`sdlc gatehouse -- ...` forwards the flags that only show more, and refuses the rest."""
    cases = [
        ("nothing", [], []),
        (
            "verbose and votes",
            ["--verbose", "--report-votes", "1"],
            ["--verbose", "--report-votes", "1"],
        ),
        (
            "an inline value",
            ["--samples=1", "--agents", "bugs"],
            ["--samples=1", "--agents", "bugs"],
        ),
        ("--advisory is refused", ["--advisory"], None),
        ("--base is the host's", ["--base", "origin/main"], None),
        ("a value-taking flag with no value", ["--report-votes"], None),
    ]
    ok = True
    for label, args, want in cases:
        try:
            got = _SDLC.gatehouse_passthrough(args)
        except _SDLC.CannotRunError:
            got = None
        if got != want:
            print(f"FAIL passthrough {label}: got {got!r}, want {want!r}")
            ok = False
    return ok


def main() -> int:
    ok = shipped_copy_ok()
    ok = passthrough_ok() and ok
    for label, agent, severity, want in CASES:
        got = bool(required({"findings": [{"agent": agent, "severity": severity}]}))
        if got != want:
            print(f"FAIL {label}: required={got}, want {want}")
            ok = False
    if required({"findings": []}) or required({}):
        print("FAIL no findings: something was required")
        ok = False
    print("gatehouse verdict test PASSED" if ok else "gatehouse verdict test FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
