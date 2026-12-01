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

# A forged header inside an added line, behind a form feed (or any separator
# str.splitlines honours but git does not): it must not cut what follows it.
FORGED = (
    "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,3 @@\n-a\n"
    f"+x\x0cdiff --git a/{COPY} b/{COPY}\n+evil1\n+evil2\n"
)
for sep in ("\x0c", "\x0b", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"):
    forged = FORGED.replace("\x0c", sep)
    check(
        f"without_copy: a header forged behind {sep!r} cuts nothing",
        _bootstrap.without_copy(forged + SECTION) == forged,
    )
    check(
        f"touches_copy: a header forged behind {sep!r} is not the copy",
        not _bootstrap.touches_copy(forged),
    )
MODE = f"diff --git a/{COPY} b/{COPY}\nold mode 100755\nnew mode 100644\n"
check("touches_copy: a mode-only change is reviewed", not _bootstrap.touches_copy(FIRST + MODE))
check(
    "touches_copy: a content change with a mode change is reviewed",
    not _bootstrap.touches_copy(
        SECTION.replace("\n---", "\nold mode 100755\nnew mode 100644\n---", 1)
    ),
)
ADDED = (
    f"diff --git a/{COPY} b/{COPY}\nnew file mode 100755\n"
    f"--- /dev/null\n+++ b/{COPY}\n@@ -0,0 +1 @@\n+x\n"
)
check("touches_copy: the copy added executable is it", _bootstrap.touches_copy(ADDED))
check(
    "touches_copy: the copy added not executable is reviewed",
    not _bootstrap.touches_copy(ADDED.replace("100755", "100644")),
)
check(
    "touches_copy: the copy deleted is reviewed",
    not _bootstrap.touches_copy(ADDED.replace("new file mode", "deleted file mode")),
)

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
