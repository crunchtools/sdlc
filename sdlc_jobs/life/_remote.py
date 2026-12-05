"""The deploy host, as `sdlc deploy` via ssh works on it: commands sdlc wrote, never a repo.

Every command here is an argv this module builds from sdlc's own words and
values already checked against a shape (the service, the unit, the digest, the
srv path, a port, a health path); it reaches the host as one `shlex.join`ed
string, so the host's shell sees each value as one quoted word. Nothing a
repo's pyproject.toml supplies is ever a command, an option or shell text on the
host (docs/lifecycle.md: parameters, never a command).

`Shell` is how a command reaches the host. `Ssh` is the real one, with the
`ssh` credential as its key and the host key the hosts file pins, and nothing
from the machine's own ~/.ssh: no config, no agent, no known_hosts. Suites
pass a shell that runs the same strings in a container standing in for the
host, or in a temporary directory.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import subprocess
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from sdlc_jobs._core import CannotRunError
from sdlc_jobs.life._runner import RefusedError

# How long one command on the host may take; a pull is the long one.
COMMAND_TIMEOUT = 120
PULL_TIMEOUT = 600
REVISION = "org.opencontainers.image.revision"
# The outgoing images kept as the way back (constitution R5), as the deploy robot keeps them.
ROLLBACKS_KEPT = 2
TAG_SUFFIX = 12
# ssh's own exit status when it failed, never the remote command's.
SSH_FAILED = 255
# How long the call's own ssh-agent has to start, load the key and stop.
AGENT_READY = 10
# Where the outgoing unit and its revision are saved: the host's, not /srv's,
# because /srv's copy is the record and is restored from its own git.
KEEP = "/var/lib/sdlc/deploy"
SYSTEMD = "/etc/systemd/system"
# What the one literal script sdlc runs through `sh -c` writes: its arguments
# are data, $1 the text and $2 the file.
_WRITE = 'umask 022 && printf "%s" "$1" > "$2.part" && mv -f "$2.part" "$2"'


class Shell(Protocol):
    def __call__(self, argv: list[str], timeout: int) -> subprocess.CompletedProcess[str]: ...


@dataclass(frozen=True)
class Ssh:
    """`ssh` to `target` with only the key and host key given: BatchMode, no ~/.ssh.

    The key reaches ssh through an agent of this call's own, loaded from
    stdin, so it is only ever in memory (constitution P1): never a file, an
    argv or the environment. The agent ends with the call.
    """

    target: str
    port: int | None
    key: str  # the private key, the `ssh` credential's text
    hostkey: str  # "<type> <base64>", the line the hosts file pins
    role: str

    def __call__(self, argv: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        alias = f"sdlc-{self.role}"
        with tempfile.TemporaryDirectory() as scratch:
            sock, known = Path(scratch) / "agent", Path(scratch) / "known_hosts"
            known.write_text(f"{alias} {self.hostkey}\n")
            cmd = [
                "ssh", "-F", "/dev/null", "-o", "IdentityFile=none",
                "-o", f"IdentityAgent={sock}", "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={known}",
                "-o", "GlobalKnownHostsFile=/dev/null", "-o", f"HostKeyAlias={alias}",
                "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15",
            ]  # fmt: skip
            if self.port is not None:
                cmd += ["-p", str(self.port)]
            cmd += ["--", self.target, shlex.join(argv)]
            with _agent(sock, self.key):
                try:
                    done = subprocess.run(
                        cmd, capture_output=True, text=True, timeout=timeout, check=False
                    )
                except subprocess.TimeoutExpired:
                    raise CannotRunError(f"{argv[0]} on the host ran past {timeout}s") from None
                except OSError as exc:
                    raise CannotRunError(f"ssh could not run: {exc}") from exc
        # The host was not reached: no command ran.
        if done.returncode == SSH_FAILED:
            err = (done.stderr or "").strip().splitlines()
            raise CannotRunError(f"ssh to {self.target} failed: {err[-1] if err else 'exit 255'}")
        return done


@contextlib.contextmanager
def _agent(sock: Path, key: str) -> Iterator[None]:
    """An ssh-agent on `sock` holding `key`, read from stdin; stopped on the way out."""
    try:
        agent = subprocess.Popen(  # the agent's own argv: sdlc's words and a scratch path
            ["ssh-agent", "-D", "-a", str(sock)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise CannotRunError(f"ssh-agent could not run: {exc}") from exc
    try:
        deadline = time.monotonic() + AGENT_READY
        while not sock.exists():
            if agent.poll() is not None or time.monotonic() > deadline:
                raise CannotRunError("ssh-agent did not start")
            time.sleep(0.05)
        try:
            added = subprocess.run(
                ["ssh-add", "-q", "-"],
                input=key.strip() + "\n",
                env={**os.environ, "SSH_AUTH_SOCK": str(sock)},
                capture_output=True,
                text=True,
                timeout=AGENT_READY,
                check=False,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise CannotRunError(f"ssh-add could not load the ssh credential: {exc}") from None
        if added.returncode != 0:
            raise CannotRunError("the ssh credential is not a private key ssh-add can load")
        yield
    finally:
        _stop(agent)


def _stop(agent: subprocess.Popen[bytes]) -> None:
    """End the agent, killing it if it will not stop; never raises, so no error is masked."""
    agent.terminate()
    try:
        agent.wait(timeout=AGENT_READY)
    except subprocess.TimeoutExpired:
        agent.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            agent.wait(timeout=AGENT_READY)


@dataclass
class Host:
    """The host's commands, by what they are for. `shell` reaches it."""

    shell: Shell
    systemd: str = SYSTEMD
    keep: str = KEEP

    def must(self, argv: list[str], timeout: int = COMMAND_TIMEOUT) -> str:
        """argv's output, or a 2 naming the command and its last word."""
        done = self.shell(argv, timeout)
        if done.returncode != 0:
            err = (done.stderr or done.stdout or "").strip().splitlines()
            last = err[-1] if err else f"exit {done.returncode}"
            raise CannotRunError(f"`{shlex.join(argv[:3])}` failed on the host: {last}")
        return done.stdout or ""

    # files ---------------------------------------------------------------

    def read(self, path: str) -> str | None:
        """The file's text, or None when there is none."""
        done = self.shell(["cat", "--", path], COMMAND_TIMEOUT)
        if done.returncode != 0:
            if self.shell(["test", "-e", path], COMMAND_TIMEOUT).returncode != 0:
                return None
            raise CannotRunError(
                f"{path} cannot be read on the host: {(done.stderr or '').strip()}"
            )
        return done.stdout

    def write(self, path: str, text: str) -> None:
        self.must(["sh", "-c", _WRITE, "sh", text, path])

    # the unit --------------------------------------------------------------

    def installed(self, unit: str) -> str:
        return f"{self.systemd}/{unit}"

    def install(self, source: str, unit: str) -> None:
        """Copy `source` into place as `unit`, label it, and have systemd read it again."""
        dest = self.installed(unit)
        self.must(["install", "-m", "0644", "--", source, dest])
        self.must(["restorecon", "--", dest])
        self.must(["systemctl", "daemon-reload"])

    def restart(self, unit: str) -> None:
        self.must(["systemctl", "restart", "--", unit], timeout=PULL_TIMEOUT)

    def active(self, unit: str) -> bool:
        done = self.shell(["systemctl", "is-active", "--", unit], COMMAND_TIMEOUT)
        return (done.stdout or "").strip() == "active"

    # the container -----------------------------------------------------------

    def running(self, service: str) -> tuple[str, str] | None:
        """The running container's image id and revision label, or None when it is not there."""
        fmt = '{{.Image}}\t{{index .Config.Labels "' + REVISION + '"}}'
        done = self.shell(
            ["podman", "container", "inspect", "--format", fmt, "--", service], COMMAND_TIMEOUT
        )
        if done.returncode != 0:
            return None
        image, _, revision = (done.stdout or "").strip().partition("\t")
        return image, revision.strip()

    def image_id(self, ref: str) -> str | None:
        """The local image id `ref` names, or None when the host has no such image."""
        done = self.shell(
            ["podman", "image", "inspect", "--format", "{{.Id}}", "--", ref], COMMAND_TIMEOUT
        )
        found = (done.stdout or "").strip()
        return found if done.returncode == 0 and found else None

    def pull(self, ref: str) -> None:
        self.must(["podman", "pull", "--quiet", "--", ref], timeout=PULL_TIMEOUT)

    def keep_image(self, image_id: str, name: str, revision: str) -> str:
        """Tag the outgoing image `localhost/<name>:rollback-<revision:12>`; keep the newest two."""
        tag = f"localhost/{name}:rollback-{revision[:TAG_SUFFIX]}"
        self.must(["podman", "tag", image_id, tag])
        listed = self.must(["podman", "images", "--format", "json", "--", f"localhost/{name}"])
        try:
            images = json.loads(listed or "[]")
        except ValueError as exc:
            raise CannotRunError(f"podman images on the host is not JSON: {exc}") from exc
        prefix = f"localhost/{name}:rollback-"
        tagged = sorted(
            (
                (int(img.get("Created", 0) or 0), n)
                for img in images if isinstance(img, dict)
                for n in img.get("Names") or [] if isinstance(n, str) and n.startswith(prefix)
            ),
            reverse=True,
        )  # fmt: skip
        # The tag just made is always kept, whatever its image's age.
        doomed = [n for _, n in tagged if n != tag][ROLLBACKS_KEPT - 1 :]
        for old in doomed:
            self.shell(
                ["podman", "rmi", "--", old], COMMAND_TIMEOUT
            )  # a tag that will not go fails no deploy
        return tag

    # health ------------------------------------------------------------------

    def healthy(self, port: int, path: str) -> tuple[bool, str]:
        """sdlc's own probe: GET http://127.0.0.1:<port><path> on the host, 2xx passing."""
        url = f"http://127.0.0.1:{port}{path}"
        done = self.shell(
            ["curl", "-sS", "-o", "/dev/null", "--max-time", "5", "-w", "%{http_code}", "--", url],
            COMMAND_TIMEOUT,
        )
        code = (done.stdout or "").strip()
        return bool(re.fullmatch(r"2[0-9][0-9]", code)), f"{url} answered {code or 'nothing'}"

    # /srv's git --------------------------------------------------------------

    def git(self, srv: str, *args: str) -> subprocess.CompletedProcess[str]:
        return self.shell(["git", "-C", srv, *args], COMMAND_TIMEOUT)


def point(text: str, image: str, to: str) -> str:
    """The unit with its one reference to `image` made `to`; a 1 when it has not exactly one.

    A unit names its image in `podman run ... <image>[:tag][@digest]`, or as a
    Quadlet's `Image=`: either way the reference, and nothing else, is rewritten.
    """
    ref = re.compile(
        rf"(?<![A-Za-z0-9_./-]){re.escape(image)}(?::[A-Za-z0-9._-]+)?(?:@sha256:[0-9a-f]{{64}})?"
        r"(?![A-Za-z0-9_.:@/-])"
    )
    found = ref.findall(text)
    if len(found) != 1:
        raise RefusedError(
            f"the unit names {image} {len(found)} times, and sdlc pins exactly one reference"
        )
    return ref.sub(to, text)


def pins(text: str | None, image: str, digest: str) -> bool:
    """Whether the unit's text names `image@digest`."""
    return text is not None and f"{image}@{digest}" in text
