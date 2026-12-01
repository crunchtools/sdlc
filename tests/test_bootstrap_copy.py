#!/usr/bin/env python3
"""sdlc_jobs/_bootstrap.py: a repo's `.sdlc/bin/sdlc` judged against the shipped bootstrap.

`stale` is what `check` fails a copy on, and `without_copy` is what spares
Gatehouse the one section that is the released file. Both are pinned here
against the checkout's own bin/sdlc-bootstrap.

Run: tests/test_bootstrap_copy.py   (needs python3 only)
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest import mock

import sdlc_root
from fake_github import check, finish

from sdlc_jobs import _bootstrap
from sdlc_jobs._core import CannotRunError

SHIPPED = (sdlc_root.ROOT / "bin" / "sdlc-bootstrap").read_bytes()
COPY = ".sdlc/bin/sdlc"
FIRST = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n"
SECOND = (
    "diff --git a/z.py b/z.py\nnew file mode 100644\n--- /dev/null\n+++ b/z.py\n@@ -0,0 +1 @@\n+z\n"
)
SECTION = f"diff --git a/{COPY} b/{COPY}\n--- a/{COPY}\n+++ b/{COPY}\n@@ -1 +1 @@\n-old\n+new\n"
LOOKALIKE = (
    f"diff --git a/x/{COPY} b/x/{COPY}\n--- a/x/{COPY}\n+++ b/x/{COPY}\n@@ -1 +1 @@\n-1\n+2\n"
)


def tree(copy: bytes | None) -> Path:
    root = Path(tempfile.mkdtemp(prefix="sdlc-bootstrap-test-"))
    if copy is not None:
        (root / ".sdlc" / "bin").mkdir(parents=True)
        (root / COPY).write_bytes(copy)
    return root


# --- without_copy / touches_copy ---------------------------------------------

check(
    "without_copy: the section in the middle goes, the rest keeps its order",
    _bootstrap.without_copy(FIRST + SECTION + SECOND) == FIRST + SECOND,
)
check("without_copy: the first section goes", _bootstrap.without_copy(SECTION + FIRST) == FIRST)
check("without_copy: the last section goes", _bootstrap.without_copy(FIRST + SECTION) == FIRST)
check("without_copy: only the copy leaves nothing", _bootstrap.without_copy(SECTION) == "")
check(
    "without_copy: a diff without it is returned as it was",
    _bootstrap.without_copy(FIRST + SECOND) == FIRST + SECOND,
)
check(
    "without_copy: another file of the same name elsewhere stays",
    _bootstrap.without_copy(FIRST + LOOKALIKE) == FIRST + LOOKALIKE,
)
check("touches_copy: a diff with the section", _bootstrap.touches_copy(FIRST + SECTION))
check("touches_copy: a diff without it", not _bootstrap.touches_copy(FIRST + SECOND))
check("touches_copy: a lookalike path is not it", not _bootstrap.touches_copy(LOOKALIKE))
check(
    "touches_copy: CRLF line ends still match",
    _bootstrap.touches_copy(SECTION.replace("\n", "\r\n")),
)

# --- is_shipped / stale -------------------------------------------------------

check("is_shipped: the shipped bytes", _bootstrap.is_shipped(SHIPPED))
check("is_shipped: any other bytes are not", not _bootstrap.is_shipped(SHIPPED + b"\n"))
check("stale: no copy is no question", _bootstrap.stale(tree(None)) is None)
check("stale: an identical copy is current", _bootstrap.stale(tree(SHIPPED)) is None)
why = _bootstrap.stale(tree(SHIPPED + b"# edited\n")) or ""
check("stale: a different copy names the file", COPY in why, why)
check("stale: and the command that replaces it", "podman run" in why, why)

with mock.patch.object(_bootstrap, "SHIPPED", (Path(tempfile.gettempdir()) / "no-such-bootstrap",)):
    check(
        "stale: no copy with nothing shipped is still no question",
        _bootstrap.stale(tree(None)) is None,
    )
    try:
        _bootstrap.stale(tree(SHIPPED))
    except CannotRunError as err:
        check(
            "stale: nothing shipped to compare with is a CannotRunError",
            "ships no bootstrap" in str(err),
        )
    else:
        check("stale: nothing shipped to compare with is a CannotRunError", False)

if __name__ == "__main__":
    sys.exit(finish())
