"""The lifecycle commands: `sdlc hotfix`, `test`, `vibe`, `release` and `deploy`.

docs/lifecycle.md is the design. `bin/sdlc` runs each one here, in the image,
as `sdlc life <command> [args]`; `sdlc_jobs.life.<command>` implements it with a
`main(argv) -> int`, and a command with no module yet is a 2 that says so.

Before that run the launcher asks `sdlc life-mounts <command>` which of the
machine's credential files the command may have, and mounts exactly those,
read-only, in _mounts.SECRETS by name. The image names them and the launcher mounts
them, as `plan` names the steps the launcher runs: nothing a credential holds
ever passes through an environment variable, an argv or the tree.

Nothing here is a CI job: `sdlc event` must never find a `run` or `main` in this
package, so the entry is `dispatch`.
"""

from __future__ import annotations

import importlib
import sys

from sdlc_jobs._core import CANNOT_RUN, CLEAN, CannotRunError
from sdlc_jobs.life import _hosts

COMMANDS = ("hotfix", "test", "vibe", "release", "deploy")

# The credentials each command may be handed. A seat's `hotfix --until pr`
# needs none of hotfix's; a step that needs one it was not handed is a 2 naming
# it (_secrets.credential), so the list is what may be mounted, not what must.
CREDENTIALS: dict[str, tuple[str, ...]] = {
    "hotfix": ("github", "desk", "rt"),
    "test": (),
    "vibe": (),
    "release": ("github", "desk"),
    "deploy": ("desk", "rt"),
}

_USAGE = "usage: sdlc life <command> [args] | sdlc life-mounts <command>"


def mounts(command: str, hosts: _hosts.Hosts) -> list[tuple[str, str]]:
    """(name, host path) for each credential `command` may have that the hosts file names."""
    if command not in CREDENTIALS:
        raise CannotRunError(f"{command!r} is not a lifecycle command: {', '.join(COMMANDS)}")
    return [(n, hosts.files[n]) for n in CREDENTIALS[command] if n in hosts.files]


def dispatch(argv: list[str]) -> int:
    """`life-mounts <command>`, or `life <command> [args]`: the command's own 0, 1 or 2."""
    # The word and a command it knows, the same refusal for both words.
    if argv[:1] not in (["life"], ["life-mounts"]) or argv[1:2] not in [[c] for c in COMMANDS]:
        print(_USAGE, file=sys.stderr)
        return CANNOT_RUN
    word, command, rest = argv[0], argv[1], argv[2:]
    try:
        if word == "life-mounts":
            for name, path in mounts(command, _hosts.load()):
                print(f"{name}\t{path}")
            return CLEAN
        try:
            module = importlib.import_module(f"sdlc_jobs.life.{command}")
        except ModuleNotFoundError as exc:
            if exc.name != f"sdlc_jobs.life.{command}":
                raise
            print(
                f"sdlc {command}: COULD NOT RUN: not built yet "
                f"(docs/lifecycle.md, the build plan names the piece that adds it)",
                file=sys.stderr,
            )
            return CANNOT_RUN
        rc: int = module.main(rest)
    except CannotRunError as exc:
        print(f"sdlc {command}: COULD NOT RUN: {exc}", file=sys.stderr)
        return CANNOT_RUN
    return rc
