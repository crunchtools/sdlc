"""The lifecycle commands: `sdlc hotfix`, `test`, `vibe`, `release` and `deploy`.

docs/lifecycle.md is the design. `bin/sdlc` runs each one here, in the image,
as `sdlc life <command> [args]`; `sdlc_jobs.life.<command>` implements it with a
`main(argv) -> int`, and a command with no module yet is a 2 that says so.

The launcher asks `sdlc life-mounts <command>` which of the machine's credential
files the command may have, and `sdlc life-plan <command> [args]` for its steps
and the credentials each declares; then it runs each step in a container of
its own, `sdlc life <command> --step <name> [args]`, with only that step's
credentials mounted read-only in _mounts.SECRETS by name. The image names them
and the launcher mounts them, as `plan` names the steps of a check: nothing a
credential holds ever passes through an environment variable, an argv or the
tree.

Nothing here is a CI job: `sdlc event` must never find a `run` or `main` in this
package, so the entry is `dispatch`.
"""

from __future__ import annotations

import importlib
import sys
from types import ModuleType

from sdlc_jobs._core import CANNOT_RUN, CLEAN, FOUND, CannotRunError
from sdlc_jobs.life import _hosts

COMMANDS = ("hotfix", "test", "vibe", "release", "deploy")

# The credentials each command may be handed; each step declares which of
# them it reads (_runner.Step.needs). A seat's `hotfix --until pr` needs none
# of hotfix's; a step that needs one it was not handed is a 2 naming it
# (Run.credential), so the list is what may be mounted, not what must.
CREDENTIALS: dict[str, tuple[str, ...]] = {
    "hotfix": ("github", "desk", "rt"),
    "test": (),
    "vibe": (),
    # openbao: the key that can only mint github, never the deploy key ([openbao]).
    "release": ("github", "desk", "openbao"),
    "deploy": ("desk", "rt", "nagios", "ssh"),
}

_USAGE = (
    "usage: sdlc life <command> [args] | sdlc life-plan <command> [args] "
    "| sdlc life-mounts <command>"
)
_WORDS = (["life"], ["life-plan"], ["life-mounts"])
_VERDICTS = (CLEAN, FOUND, CANNOT_RUN)


def mounts(command: str, hosts: _hosts.Hosts) -> list[tuple[str, str]]:
    """(name, host path) for each credential `command` may have that the hosts file names."""
    if command not in CREDENTIALS:
        raise CannotRunError(f"{command!r} is not a lifecycle command: {', '.join(COMMANDS)}")
    names = [n for n in CREDENTIALS[command] if n in hosts.files]
    if command == "release" and hosts.openbao is None:
        # A release reaches no host but OpenBao's: with none to mint github, no key.
        names = [n for n in names if n != "openbao"]
    return [(n, hosts.files[n]) for n in names]


def dispatch(argv: list[str]) -> int:
    """`life-mounts <command>`, `life-plan <command> [args]` or `life <command> [args]`.

    The command's own 0, 1 or 2. Anything else it raises or returns is a 2,
    except argparse's own exit: 0 for --help, 2 for a usage error.
    """
    # The word and a command it knows, the same refusal for every word.
    if argv[:1] not in _WORDS or argv[1:2] not in [[c] for c in COMMANDS]:
        print(_USAGE, file=sys.stderr)
        return CANNOT_RUN
    word, command, rest = argv[0], argv[1], argv[2:]
    try:
        if word == "life-mounts":
            for name, path in mounts(command, _hosts.load()):
                print(f"{name}\t{path}")
            rc: object = CLEAN
        else:
            rc = _command(command).main(["--plan", *rest] if word == "life-plan" else rest)
    except CannotRunError as exc:
        print(f"sdlc {command}: COULD NOT RUN: {exc}", file=sys.stderr)
        rc = CANNOT_RUN
    except SystemExit as exc:  # argparse's own: 0 for --help, 2 for a usage error
        rc = exc.code if exc.code in (CLEAN, CANNOT_RUN) else CANNOT_RUN
    except Exception as exc:  # anything unjudged is a 2, never a traceback's 1
        print(f"sdlc {command}: COULD NOT RUN: {type(exc).__name__}: {exc}", file=sys.stderr)
        rc = CANNOT_RUN
    return rc if type(rc) is int and rc in _VERDICTS else CANNOT_RUN


def _command(command: str) -> ModuleType:
    """sdlc_jobs.life.<command>, or a 2 saying it is not built yet."""
    try:
        return importlib.import_module(f"sdlc_jobs.life.{command}")
    except ModuleNotFoundError as exc:
        if exc.name != f"sdlc_jobs.life.{command}":
            raise
        raise CannotRunError(
            "not built yet (docs/lifecycle.md, the build plan names the piece that adds it)"
        ) from None
