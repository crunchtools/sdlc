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
It lives an hour, so each step mints its own, and a step that waits longer (an
image build's landing run can take eighty minutes) reads github through
Renewing, which mints afresh before the hour is out, or once on a 401.
"""

from __future__ import annotations

import atexit
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sdlc_jobs._core import CannotRunError
from sdlc_jobs._github import JSON, Api, ApiError, GitHub
from sdlc_jobs.life import _hosts, _remote
from sdlc_jobs.life._runner import Run

# What the OpenBao host installs as the key's forced command (docs/lifecycle.md).
SCRIPT = Path(__file__).with_name("openbao-token.sh")
# The JWT signs, the App mints: a few seconds, with ssh's own setup.
MINT_TIMEOUT = 60
# An installation token as GitHub issues it: the classic 36 characters, or the
# longer dotted form it now mints (some 390, with '.', '-' and '_').
_TOKEN = re.compile(r"ghs_[A-Za-z0-9._-]{20,2048}")
# GitHub's installation tokens live an hour; Renewing mints afresh five minutes short of it.
RENEW_AFTER = 3300.0
_UNAUTHORIZED = 401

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
    held = (id(run), repo)
    if held in _MINTED:
        return _MINTED[held]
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
    _MINTED[held] = token
    at_exit(_revoke_held, held)
    return token


def renew(
    run: Run,
    hosts: _hosts.Hosts,
    repo: str,
    shell: _remote.Shell | None = None,
    at_exit: Callable[..., object] = atexit.register,
) -> str:
    """A fresh token in place of the one the step holds, which it no longer revokes at its end."""
    _MINTED.pop((id(run), repo), None)
    return mint(run, hosts, repo, shell, at_exit)


def _revoke_held(key: tuple[int, str]) -> None:
    """At the step's end, revoke the token it holds then; every mint asks, the first one revokes."""
    token = _MINTED.pop(key, None)
    if token is not None:
        revoke(token)


def revoke(token: str, api: GitHub | None = None) -> None:
    """End the token before its hour is up; it expires anyway, so a failure only warns."""
    try:
        (api or GitHub(token)).request("DELETE", "/installation/token")
    except ApiError as err:
        print(
            f"sdlc release: could not revoke the minted token; it expires within the hour: {err}",
            file=sys.stderr,
        )


class Renewing:
    """GitHub through minted tokens, renewed before the hour is out or once on a 401.

    `mint(fresh)` returns a token and `client` makes the API over one. A token
    renewed on time is revoked at once; one renewed on a 401 is already dead,
    so it is left alone. A 401 is refused before anything is done, so the call
    is tried once more on the new token, a write included; a second 401 is the
    caller's.
    """

    def __init__(
        self,
        mint: Callable[[bool], str],
        client: Callable[[str], Api],
        clock: Callable[[], float] = time.monotonic,
        drop: Callable[[str], None] = revoke,
    ) -> None:
        self._mint, self._client, self._clock, self._drop = mint, client, clock, drop
        self._token = mint(False)
        self._api = client(self._token)
        self._since = clock()

    def _renew(self, *, alive: bool) -> None:
        old = self._token
        self._token = self._mint(True)
        self._api = self._client(self._token)
        self._since = self._clock()
        if alive:
            self._drop(old)

    def _call[T](self, call: Callable[[Api], T]) -> T:
        if self._clock() - self._since >= RENEW_AFTER:
            self._renew(alive=True)
        try:
            return call(self._api)
        except ApiError as err:
            if err.status != _UNAUTHORIZED:
                raise
        self._renew(alive=False)
        return call(self._api)

    def request(self, method: str, path: str, body: Any = None, *, accept: str = JSON) -> Any:
        """One call, on a token with time left."""
        return self._call(lambda api: api.request(method, path, body, accept=accept))

    def pages(self, path: str, key: str | None = None) -> list[Any]:
        """Every item of a list endpoint, on a token with time left."""
        return self._call(lambda api: api.pages(path, key))
