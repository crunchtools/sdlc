"""The credentials bin/sdlc mounted for this command, read where a step needs one.

Each is a file in _mounts.SECRETS by its name, mounted read-only from the path the
machine's hosts file names (constitution P1: never an environment variable, an
argv or the tree). One that is not there is a 2 naming the credential and the
step that wanted it, so "I can't do that here" is said, never guessed.
"""

from __future__ import annotations

from pathlib import Path

from sdlc_jobs._core import CannotRunError
from sdlc_jobs.life._hosts import SECRET_NAMES
from sdlc_jobs.life._mounts import SECRETS


def credential(name: str, step: str, root: Path = SECRETS) -> str:
    """The credential `name` as text, or a 2 that names it and `step`."""
    if name not in SECRET_NAMES:
        raise CannotRunError(f"{name!r} is not a credential sdlc knows: {', '.join(SECRET_NAMES)}")
    path = root / name
    try:
        value = path.read_text().strip()
    except FileNotFoundError:
        value = ""
    except (OSError, UnicodeDecodeError) as exc:
        raise CannotRunError(
            f"step {step} needs the {name} credential, and {path} cannot be read: {exc}"
        ) from exc
    if not value:
        raise CannotRunError(
            f"step {step} needs the {name} credential, and this machine has none: "
            f"name its file under [secrets] in ~/.config/sdlc/hosts.toml"
        )
    return value
