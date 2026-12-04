"""Where bin/sdlc's run_life mounts what only the host has, the same on every machine.

    HOSTS      the machine's ~/.config/sdlc/hosts.toml, read-only
    JOURNAL    <git-dir>/sdlc/life, read-write
    SECRETS    one read-only file per credential the command may have, by name

What varies by machine is in the hosts file, never here; tests point the
readers at temporary paths instead.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path("/run")
HOSTS = ROOT / "sdlc" / "hosts.toml"
JOURNAL = ROOT / "sdlc" / "journal"
SECRETS = ROOT / "secrets"
