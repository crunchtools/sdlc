"""The github credential minted at run time by the OpenBao host, never a file.

A hosts file whose [openbao] names a host role has no github file: each step
that reads the credential asks that host, over the `openbao` credential and
the host key the hosts file pins (_remote.Ssh), for a token for one repo. That
key is not the deploy key: the host's authorized_keys forces it to run
openbao-token.sh, installed there from beside this file, which reads the repo
from SSH_ORIGINAL_COMMAND, so the key can mint and do nothing else. The host
logs in to its OpenBao, signs the Ashigaru App's JWT with
the key it keeps there, and prints one installation token scoped to the repo.
The token is held in this step's memory alone and revoked when the step ends.
It lives an hour, so each step mints its own: a step that waits out an hour
and finds it expired stops with a 2, and its resume mints afresh.
"""

from __future__ import annotations

import atexit
import re
import sys
from collections.abc import Callable
from pathlib import Path

from sdlc_jobs._core import CannotRunError
from sdlc_jobs._github import ApiError, GitHub
from sdlc_jobs.life import _hosts, _remote
from sdlc_jobs.life._runner import Run

# What the OpenBao host installs as the key's forced command (docs/lifecycle.md).
SCRIPT = Path(__file__).with_name("openbao-token.sh")
# The JWT signs, the App mints: a few seconds, with ssh's own setup.
MINT_TIMEOUT = 60
# An installation token as GitHub issues it: the classic 36 characters, or the
# longer dotted form it now mints (some 390, with '.', '-' and '_').
_TOKEN = re.compile(r"ghs_[A-Za-z0-9._-]{20,2048}")

# By run and repo: a Run is one step, so a token never outlives the step that minted it.
_MINTED: dict[tuple[int, str], str] = {}


def mint(
    run: Run,
    hosts: _hosts.Hosts,
    repo: str,
    shell: _remote.Shell | None = None,
    at_exit: Callable[..., object] = atexit.register,
) -> str:
    """A token for `repo` from hosts.openbao's OpenBao, once per step; a 2 when there is none."""
    if (id(run), repo) in _MINTED:
        return _MINTED[id(run), repo]
    role = hosts.openbao
    if role is None:
        raise CannotRunError(f"{hosts.where} names no [openbao] host to mint github")
    if shell is None:
        machine = hosts.host(role)
        if machine.hostkey is None:
            raise CannotRunError(f"{hosts.where} names no host.{role}.hostkey")
        key = run.credential("openbao")
        shell = _remote.Ssh(machine.ssh, machine.port, key, machine.hostkey, role)
    # The forced command runs whatever is asked; the ask is only the repo it reads.
    done = shell([repo], MINT_TIMEOUT)
    token = (done.stdout or "").strip()
    if done.returncode != 0 or not _TOKEN.fullmatch(token):
        # Its stderr names what failed there; its stdout may hold a secret, so never.
        err = (done.stderr or "").strip().splitlines()
        why = err[-1] if err else f"exit {done.returncode}, and no token"
        raise CannotRunError(f"step {run.current}: [openbao] {role} minted no github token: {why}")
    _MINTED[id(run), repo] = token
    at_exit(revoke, token)
    return token


def revoke(token: str, api: GitHub | None = None) -> None:
    """End the token before its hour is up; it expires anyway, so a failure only warns."""
    try:
        (api or GitHub(token)).request("DELETE", "/installation/token")
    except ApiError as err:
        print(
            f"sdlc release: could not revoke the minted token; it expires within the hour: {err}",
            file=sys.stderr,
        )
