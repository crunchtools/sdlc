#!/usr/bin/env python3
"""One Containerfile reader: the root `sdlc` script and scripts/convert_repo.py name
the final stage's base exactly as sdlc_jobs does.

Each kept its own copy of the line reader, which read a heredoc's body as instructions
and ended a continued line at a blank one, so stack detection could call a container
bootc, or a bootc image a container (a2396). Both now call `_core.final_base`; this
holds them to it over the buildah fixture corpus and the shapes the copies misread.

Run: tests/test_one_reader.py   (needs python3 only)
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import sdlc_root

from sdlc_jobs import _core

ROOT = sdlc_root.ROOT
FIXTURE = ROOT / "tests" / "fixtures" / "buildah_parents.json"
BOOTC = "quay.io/fedora/fedora-bootc:43"


def load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_loader(
        name, importlib.machinery.SourceFileLoader(name, str(path))
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


S = load("sdlc_under_test", ROOT / "sdlc")
C = load("convert_repo_under_test", ROOT / "scripts" / "convert_repo.py")

READERS: dict[str, Callable[[str], str | None]] = {
    "sdlc": S.final_base,
    "convert_repo": C.final_base,
}

# What the copies misread, and the base buildah builds the last stage on.
MISREAD = {
    # A heredoc's body is no stage: `FROM p` pulls p, not the scratch the body names.
    "FROM a:1 AS one\nRUN <<EOF\nFROM scratch AS p\nEOF\nFROM p\n": "p",
    # Nor is a FROM in one the last stage.
    f"FROM fedora:43\nRUN cat <<EOF > /x\nFROM {BOOTC}\nEOF\n": "fedora:43",
    f"FROM fedora:43\nRUN <<-EOF\n\tFROM {BOOTC}\n\tEOF\n": "fedora:43",
    # A blank or comment line inside a continued instruction is skipped, not its end.
    f"FROM \\\n\n{BOOTC}\n": BOOTC,
    f"FROM \\\n# the base\n  {BOOTC}\n": BOOTC,
    f"FROM {BOOTC} AS b\nRUN true \\\n\n  && true\nFROM b\n": BOOTC,
    # `# escape=` sets the continuation character.
    f"# escape=`\nFROM `\n{BOOTC}\n": BOOTC,
    "FROM scratch\n": None,
    "ARG BASE\nFROM ${BASE}\n": None,
}


def test_every_fixture_reads_alike() -> None:
    """Each Containerfile podman built for buildah_parents.json: one answer from all."""
    cases = json.loads(FIXTURE.read_text())["cases"]
    assert cases
    for case in cases:
        cf = case["containerfile"]
        want = _core.final_base(cf)
        assert want is None or want in case["pulled"], (cf, want)
        for name, reader in READERS.items():
            assert reader(cf) == want, (name, cf)


def test_what_the_copies_misread() -> None:
    for cf, want in MISREAD.items():
        assert _core.final_base(cf) == want, cf
        for name, reader in READERS.items():
            assert reader(cf) == want, (name, cf)


def test_stack_detection_follows_the_last_stage() -> None:
    """The planner's is_bootc and convert_repo's detected_stacks, over a checkout."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        S.REPO = repo
        for cf, bootc in (
            (f"FROM fedora:43\nRUN <<EOF\nFROM {BOOTC}\nEOF\n", False),
            (f"FROM \\\n\n{BOOTC}\n", True),
        ):
            (repo / "Containerfile").write_text(cf)
            assert S.is_bootc("Containerfile") is bootc, cf
            assert ("bootc" in C.detected_stacks(repo)) is bootc, cf
            assert ("container" in C.detected_stacks(repo)) is not bootc, cf


def test_a_refusal_is_each_callers_own() -> None:
    """What the reader refuses is a 2 in the caller's own terms, not a traceback."""
    for cf, why in (
        ("FROM a:1\rFROM b:1\n", "only space, \\n and \\t"),
        ("FROM a:1\nRUN <<EOF\nx\n", "never terminated"),
    ):
        assert why in refusal_of(S.final_base, S.CannotRunError, cf), cf
        assert why in refusal_of(C.final_base, C.RefusedError, cf), cf


def refusal_of(read: Callable[[str], object], error: type[Exception], text: str) -> str:
    """The message of the `error` that `read(text)` raises, or a failed assertion."""
    try:
        read(text)
    except error as exc:
        return str(exc)
    raise AssertionError(f"accepted by {read}: {text!r}")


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
