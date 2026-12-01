"""A repo's `.sdlc/bin/sdlc`, judged against the bootstrap this image ships.

A converted repo carries bin/sdlc-bootstrap as `.sdlc/bin/sdlc` (scripts/
convert_repo.py), and nothing in it names a release, so nothing ever bumps it.
A change to the bootstrap (a1751 moved cosign) used to reach no repo: each kept
the copy it was converted with. `check` now fails a copy that differs from the
one this image ships (`stale`), so a release that changes it turns every repo
still on the old one red, with the fix in the message.

The same comparison spares Gatehouse: a copy byte for byte the shipped one is
the released file, reviewed where it was written, so its section is cut from
the diff a repo's pull request is reviewed on (`without_copy`).
"""

from __future__ import annotations

from pathlib import Path

from sdlc_jobs._core import cannot
from sdlc_jobs._tools import SHIPPED_BOOTSTRAP

COPY = ".sdlc/bin/sdlc"
# The image's (Containerfile), then a checkout's own, for the suites.
SHIPPED = (
    SHIPPED_BOOTSTRAP,
    Path(__file__).resolve().parent.parent / "bin" / "sdlc-bootstrap",
)
FIX = (
    "replace it with the released one and commit that: "
    "podman run --rm --entrypoint cat quay.io/crunchtools/sdlc:latest "
    f"{SHIPPED_BOOTSTRAP} > {COPY}"
)
SECTION = "diff --git "
COPY_SECTION = f"{SECTION}a/{COPY} b/{COPY}"


def shipped() -> bytes | None:
    """The bootstrap this image ships, or None when there is none to compare with."""
    for path in SHIPPED:
        if path.is_file():
            return path.read_bytes()
    return None


def is_shipped(copy: bytes) -> bool:
    """Whether `copy` is, byte for byte, the bootstrap this image ships."""
    ours = shipped()
    return ours is not None and copy == ours


def stale(root: Path) -> str | None:
    """Why `root`'s copy is not the shipped bootstrap, or None when it is or there is none.

    No copy is no question: crunchtools/sdlc itself and a repo not yet
    converted have none. An image with no bootstrap to compare with cannot
    judge one: a 2, never a pass.
    """
    copy = root / COPY
    if not copy.is_file():
        return None
    ours = shipped()
    if ours is None:
        cannot(f"this image ships no bootstrap to compare {COPY} with")
    if copy.read_bytes() == ours:
        return None
    return f"{COPY} is not the bootstrap this sdlc release ships; {FIX}"


def without_copy(diff: str) -> str:
    """`diff` with the copy's own section cut out; every other section as it was."""
    kept: list[str] = []
    cutting = False
    for line in diff.splitlines(keepends=True):
        if line.startswith(SECTION):
            cutting = line.rstrip("\r\n") == COPY_SECTION
        if not cutting:
            kept.append(line)
    return "".join(kept)


def touches_copy(diff: str) -> bool:
    """Whether `diff` has a section for the copy."""
    return any(line.rstrip("\r") == COPY_SECTION for line in diff.splitlines())
