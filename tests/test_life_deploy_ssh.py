#!/usr/bin/env python3
"""`sdlc deploy` via ssh must change a host only with commands sdlc wrote, and leave it sound.

Pins sdlc_jobs/life/deploy.py's `via = "ssh"` path (OverSsh, ssh_steps) and _remote.py,
_nagios.py and _hosts.py's [nagios] table against a host stand-in and a fake Nagios, RT, robot
registry and skopeo/cosign. The stand-in is a `Deploy.shell` that runs the EXACT string sdlc
builds, `sh -c shlex.join(argv)`, never an argv interpreted in Python, so what a repo's
pyproject supplies could not become host shell without showing here. Its host is real git (a
/srv copy whose upstream is a bare repo), real cat/install/mkdir, and fake systemctl, podman,
curl and restorecon driven by files under $STATE. It runs the same scenarios twice: in a
temporary directory (always), and in a container (SDLC_HOST_IMAGE) with the real paths.
The scenarios: a release pinned, installed, verified, committed, pushed, with the way back
kept and the downtime opened and ended; a failed health check rolled back to the old pin (1);
a rollback that is unhealthy too, `HOST LEFT BROKEN` (2); each refusal (1) and each could-not-
run (2) leaving the host untouched; a config or item that tries to be shell staying one quoted
word; a resume that repeats nothing; the pin rewrite; the hosts file's [nagios] and host keys.
Nothing reaches the network.

Run: tests/test_life_deploy_ssh.py   (needs python3 and git; SDLC_HOST_IMAGE=<image> also runs
it against a container standing in for the host)
"""

from __future__ import annotations

import atexit
import base64
import contextlib
import dataclasses
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime
from pathlib import Path
from typing import cast
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_life_deploy import (
    COMMIT,
    DIGEST,
    OLD_DIGEST,
    OTHER,
    REPO,
    RT_URL,
    SERVICE,
    VERSION,
    Clock,
    FakeRegistry,
    FakeRt,
    proc,
    raises,
)

from sdlc_jobs._core import CANNOT_RUN, CLEAN, FOUND, CannotRunError, Response
from sdlc_jobs.life import _hosts, _nagios, _remote, deploy
from sdlc_jobs.life._journal import Journal
from sdlc_jobs.life._runner import RefusedError, Run, plan, run_steps

# The one place the container stand-in is switched on: an image name, empty for none.
HOST_IMAGE = os.environ.get("SDLC_HOST_IMAGE", "")
UNIT = "demo.service"
IMAGE = f"quay.io/{REPO}"
NAGIOS_URL = "https://nagios.example.org/nagios/cgi-bin"
TZ = "America/New_York"
T0 = 1_800_000_000.0  # the wall clock the fake Nagios and sdlc share, advanced by the fake sleep
OLD_ID, NEW_ID = "imgold", "imgnew"
REGISTRY = b'[service."other.example.org"]\nrepo = "x/y"\n'
ROBOTS = f'[service."{SERVICE}"]\nrepo = "{REPO}"\n'.encode()
COMMENT = f"sdlc deploy {SERVICE} {VERSION}"
BROKEN = f"HOST LEFT BROKEN: {SERVICE}"
UNIT_TEXT = (
    "[Unit]\nDescription=demo\n[Service]\n"
    f"ExecStart=/usr/bin/podman run --rm --name {SERVICE} -p 8080:8080 {IMAGE}@{OLD_DIGEST}\n"
    f"ExecStopPost=/usr/bin/podman rmi {IMAGE}-other:1\n"  # a lookalike pin must leave alone
)
SCHEDULE = _nagios.CMD_SCHEDULE_HOST_SVC_DOWNTIME
DELETE = _nagios.CMD_DEL_SVC_DOWNTIME
WINDOWS = 2  # a downtime per service of the fake host
MIN_LOGGED = 12
STALE = 3  # service lists Nagios answers with a check from before the deploy
PORT = 2222
TAG = f"localhost/demo:rollback-{OTHER[:12]}"
# The saved unit as a rollback runs it: its image reference repointed at the kept image.
KEPT_TEXT = UNIT_TEXT.replace(f"{IMAGE}@{OLD_DIGEST}", TAG)


def ssh_pyproject(
    service: str = SERVICE, unit: str = UNIT, path: str = "/health", nagios: tuple[str, ...] = ()
) -> str:
    named = f"nagios = {json.dumps(list(nagios))}\n" if nagios else ""
    return (
        f'[tool.sdlc.deploy]\nvia = "ssh"\nservice = "{service}"\nhost = "web"\nunit = "{unit}"\n'
        f'health = {{ port = 8080, path = "{path}" }}\nsettle = 10\n{named}'
    )


# ------------------------------------------------------------------ the host stand-in

# Each fake logs its argv, one word per \037, then does what a systemd/podman host would, from
# files under $STATE: images/<digest> ("<image id>\t<revision>"), ids/<image id> (its revision),
# ref/<ref with / and : as _> (the image id a tag now names), override/<image id> (the id that
# actually runs in its place: a rebuild of the same commit), tags ("<tag>\t<age>\t<image id>"),
# running ("<image id>\t<revision>"), active, health/<revision> (an HTTP code), fail-restart.
LOG = r"""printf '%s' "${0##*/}" >> "$STATE/log"
for a in "$@"; do printf '\037%s' "$a" >> "$STATE/log"; done; echo >> "$STATE/log"
T=$(printf '\t')
idof() { case "$1" in
  *@sha256:*) cut -f1 "$STATE/images/${1#*@}" 2>/dev/null ;;
  localhost/*) grep "^$1$T" "$STATE/tags" | cut -f3 ;;
  *) cat "$STATE/ref/$(printf %s "$1" | tr '/:' '__')" 2>/dev/null ;;
esac; }
"""
FAKES = {
    "systemctl": r"""case "$1" in
daemon-reload) ;;
is-active) if [ -e "$STATE/active" ]; then echo active; else echo inactive; exit 3; fi ;;
restart)
  [ ! -e "$STATE/fail-restart" ] || { echo "Job for $3 failed" >&2; exit 1; }
  pat='quay.io/crunchtools/demo(@sha256:[0-9a-f]+|:[0-9A-Za-z._-]+)|localhost/demo:[0-9A-Za-z._-]+'
  ref=$(grep -oE "$pat" "$SYSTEMD/$3" | head -n 1)
  id=$(idof "$ref"); [ -n "$id" ] || { echo "no image $ref" >&2; exit 1; }
  [ ! -f "$STATE/override/$id" ] || id=$(cat "$STATE/override/$id")
  printf '%s\t%s' "$id" "$(cat "$STATE/ids/$id")" > "$STATE/running"; touch "$STATE/active" ;;
*) exit 64 ;;
esac
""",
    "podman": r"""case "$1" in
container) [ -f "$STATE/running" ] && cat "$STATE/running" || exit 1 ;;
image) id=$(idof "$6"); [ -n "$id" ] && echo "$id" || exit 1 ;;
pull) [ -f "$STATE/images/${4#*@}" ] || { echo "manifest unknown" >&2; exit 125; } ;;
tag) grep -v "^$3$T" "$STATE/tags" > "$STATE/tags.n"; n=$(wc -l < "$STATE/tags.n")
  printf '%s\t%s\t%s\n' "$3" "$((n + 1))" "$2" >> "$STATE/tags.n"
  mv "$STATE/tags.n" "$STATE/tags" ;;
images) printf '['; s=
  while IFS="$T" read -r name created _; do
    printf '%s{"Names":["%s"],"Created":%s}' "$s" "$name" "$created"; s=,
  done < "$STATE/tags"; echo ']' ;;
rmi) grep -v "^$3$T" "$STATE/tags" > "$STATE/tags.n"; mv "$STATE/tags.n" "$STATE/tags" ;;
*) exit 64 ;;
esac
""",
    "restorecon": "exit 0\n",
    "curl": r"""rev=$(cut -f2 "$STATE/running" 2>/dev/null)
[ -n "$rev" ] || { printf 000; exit 7; }
cat "$STATE/health/$rev" 2>/dev/null || printf 200
""",
}
# Seeds the host as a deploy finds it: the old release running and committed in /srv.
RESET = r"""set -e
: "${SRV:?}" "${STATE:?}" "${REMOTE:?}"
rm -rf "$SRV" "$REMOTE" "$STATE" "$KEEP"; rm -f "$SYSTEMD"/*.service
mkdir -p "$STATE/images" "$STATE/health" "$STATE/ids" "$STATE/ref" "$STATE/override"
mkdir -p "$SYSTEMD" "$(dirname "$REMOTE")"
: > "$STATE/log"; : > "$STATE/tags"; T=$(printf '\t')
printf '%s%s%s' "$NEW_ID" "$T" "$NEW_REV" > "$STATE/images/$NEW_DIGEST"
printf '%s%s%s' "$OLD_ID" "$T" "$OLD_REV" > "$STATE/images/$OLD_DIGEST"
printf '%s' "$NEW_REV" > "$STATE/ids/$NEW_ID"; printf '%s' "$OLD_REV" > "$STATE/ids/$OLD_ID"
git init -q --bare -b main "$REMOTE"; git clone -q "$REMOTE" "$SRV" 2>/dev/null
mkdir -p "$SRV/$(dirname "$COPY")"; printf '%s' "$UNIT_TEXT" > "$SRV/$COPY"
git -C "$SRV" add -A; git -C "$SRV" commit -q -m seed; git -C "$SRV" push -q -u origin HEAD
printf '%s' "$UNIT_TEXT" > "$SYSTEMD/$UNIT"
cp "$STATE/images/$OLD_DIGEST" "$STATE/running"; touch "$STATE/active"
"""
GIT_ENV = {
    "GIT_AUTHOR_NAME": "Stand In",
    "GIT_AUTHOR_EMAIL": "stand-in@example.org",
    "GIT_COMMITTER_NAME": "Stand In",
    "GIT_COMMITTER_EMAIL": "stand-in@example.org",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


class StandIn:
    """A host: a temporary directory, or a container; one `shell` that runs sdlc's strings."""

    def __init__(self, image: str | None) -> None:
        self.ctr = ""
        self.sent: list[list[str]] = []  # every argv sdlc handed the host, as built
        if image is None:
            self.root = tempfile.mkdtemp(prefix="sdlc-host-")
            self.bin, self.srv, self.state = (f"{self.root}/{n}" for n in ("bin", "srv", "state"))
            self.systemd, self.keep = f"{self.root}/systemd", f"{self.root}/keep"
            self.remote = f"{self.root}/remote.git"
        else:
            self.root = "/"
            self.bin, self.srv, self.state = "/usr/local/bin", "/srv", "/state"
            self.systemd, self.keep = _remote.SYSTEMD, _remote.KEEP
            self.remote = "/remote.git"
            made = subprocess.run(
                ["podman", "run", "-d", "--user", "0", "--entrypoint", "sleep", image, "infinity"],
                capture_output=True, text=True, check=True,
            )  # fmt: skip
            self.ctr = made.stdout.strip()
        self.env = {"STATE": self.state, "SYSTEMD": self.systemd, **GIT_ENV}
        for name, body in FAKES.items():
            self.put(f"{self.bin}/{name}", f"#!/bin/sh\n{LOG}{body}", "755")

    def close(self) -> None:
        if self.ctr:
            subprocess.run(
                ["podman", "rm", "-f", "-t", "0", self.ctr], capture_output=True, check=False
            )
        else:
            shutil.rmtree(self.root, ignore_errors=True)

    def _raw(
        self, cmd: list[str], env: Mapping[str, str] | None = None, timeout: int = 120
    ) -> subprocess.CompletedProcess[str]:
        env = {**self.env, **(env or {})}
        if self.ctr:
            flags = [w for k, v in env.items() for w in ("-e", f"{k}={v}")]
            cmd = ["podman", "exec", "-i", *flags, self.ctr, *cmd]
            return subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, check=False,
                stdin=subprocess.DEVNULL,
            )  # fmt: skip
        path = f"{self.bin}:{os.environ['PATH']}"
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False,
            stdin=subprocess.DEVNULL, env={**os.environ, **env, "PATH": path}, cwd=self.root,
        )  # fmt: skip

    def __call__(self, argv: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        """_remote.Shell: the host's own sh runs the one string sdlc built."""
        self.sent.append(list(argv))
        return self._raw(["sh", "-c", shlex.join(argv)], timeout=timeout)

    def sh(self, script: str, env: Mapping[str, str] | None = None) -> str:
        done = self._raw(["sh", "-c", script], env)
        assert done.returncode == 0, f"{script}: {done.stderr}"
        return done.stdout

    def put(self, path: str, text: str, mode: str = "644") -> None:
        script = 'mkdir -p "$(dirname "$2")" && printf "%s" "$1" > "$2" && chmod "$3" "$2"'
        done = self._raw(["sh", "-c", script, "sh", text, path, mode])
        assert done.returncode == 0, done.stderr

    def read(self, path: str) -> str | None:
        done = self._raw(["cat", "--", path])
        return done.stdout if done.returncode == 0 else None

    def git(self, repo: str, *args: str) -> str:
        done = self._raw(["git", "-C", repo, *args])
        assert done.returncode == 0, f"git {args}: {done.stderr}"
        return done.stdout.strip()

    def log(self) -> list[tuple[str, ...]]:
        """Each fake's argv as the host's shell delivered it."""
        text = self.read(f"{self.state}/log") or ""
        return [tuple(line.split("\037")) for line in text.splitlines() if line]

    def reset(self, service: str, unit: str, unit_text: str) -> None:
        copy = f"{service}/config/{unit}"
        self.sh(RESET, {
            "SRV": self.srv, "REMOTE": self.remote, "KEEP": self.keep, "COPY": copy,
            "UNIT": unit, "UNIT_TEXT": unit_text, "NEW_ID": NEW_ID, "OLD_ID": OLD_ID,
            "NEW_DIGEST": DIGEST, "OLD_DIGEST": OLD_DIGEST, "NEW_REV": COMMIT, "OLD_REV": OTHER,
        })  # fmt: skip
        self.sent.clear()


_HOSTS: dict[str, StandIn] = {}
_MODES: list[str] = []


def modes() -> list[str]:
    """`local` always; `container` too when SDLC_HOST_IMAGE names an image and podman runs."""
    if not _MODES:
        _MODES.append("local")
        if not HOST_IMAGE:
            print("note: SDLC_HOST_IMAGE is unset; the container stand-in is skipped")
        elif subprocess.run(["podman", "version"], capture_output=True, check=False).returncode:
            print("note: podman does not work here; the container stand-in is skipped")
        else:
            _MODES.append("container")
    return _MODES


def standin(mode: str) -> StandIn:
    if mode not in _HOSTS:
        _HOSTS[mode] = StandIn(HOST_IMAGE if mode == "container" else None)
    return _HOSTS[mode]


def close_hosts() -> None:
    for host in _HOSTS.values():
        host.close()
    _HOSTS.clear()


atexit.register(close_hosts)


# ------------------------------------------------------------------ Nagios, and the one Http


class FakeNagios:
    """statusjson.cgi and cmd.cgi: the hosts and their services' states, the downtime held."""

    def __init__(self, hosts: dict[str, dict[str, int]], now: Callable[[], float]) -> None:
        self.hosts, self.downtimes, self.now = hosts, {}, now
        self.cmds: list[tuple[int, dict[str, str]]] = []
        self.stale_polls = 0  # the next N service lists carry a last check from before the deploy
        self.never = False  # no check ever happens again
        self.polls = 0
        self.polls_at_delete: list[int] = []  # how many service lists had been read at each end
        self.refuse_delete = False  # cmd.cgi turns down every DEL_SVC_DOWNTIME

    def __call__(
        self, _method: str, url: str, headers: Mapping[str, str], payload: bytes | None
    ) -> Response:
        assert headers["Authorization"] == "Basic " + base64.b64encode(b"sdlc:pw").decode()
        parts = urllib.parse.urlsplit(url)
        assert parts.path.startswith("/nagios/cgi-bin/"), url
        if parts.path.endswith("/cmd.cgi"):
            return self.command(dict(urllib.parse.parse_qsl((payload or b"").decode())))
        ask = dict(urllib.parse.parse_qsl(parts.query))
        host = ask.get("hostname", "")
        data = {
            "hostlist": lambda: {"hostlist": dict.fromkeys(self.hosts, 0)},
            "servicelist": lambda: {"servicelist": {host: self.services(host)}},
            "downtimelist": lambda: {
                "downtimelist": {
                    str(i): d for i, d in self.downtimes.items() if d["host_name"] == host
                }
            },
        }[ask["query"]]()
        return Response(200, json.dumps({"result": {"type_code": 0}, "data": data}).encode())

    def services(self, host: str) -> dict[str, dict[str, int]]:
        """Each service's state and last check: now, by the test's clock, unless held stale."""
        self.polls += 1
        stale = self.never or self.stale_polls > 0
        self.stale_polls = max(self.stale_polls - 1, 0)
        checked = 0 if stale else int(self.now() * 1000)
        return {
            n: {"status": st, "last_check": checked} for n, st in self.hosts.get(host, {}).items()
        }

    def command(self, form: dict[str, str]) -> Response:
        cmd = int(form["cmd_typ"])
        self.cmds.append((cmd, form))
        if cmd == _nagios.CMD_SCHEDULE_HOST_SVC_DOWNTIME:
            then = time.strptime(form["end_time"], _nagios.WALL_CLOCK)
            wall = datetime(*then[:6], tzinfo=ZoneInfo(TZ))
            end_ms = int(wall.timestamp() * 1000)
            for service in self.hosts[form["host"]]:
                self.downtimes[len(self.cmds) * 100 + len(self.downtimes)] = {
                    "downtime_id": len(self.cmds) * 100 + len(self.downtimes),
                    "host_name": form["host"], "service_description": service,
                    "author": form["com_author"], "comment": form["com_data"], "end_time": end_ms,
                }  # fmt: skip
        elif cmd == _nagios.CMD_DEL_SVC_DOWNTIME and self.refuse_delete:
            return Response(
                200, b"<div class='errorMessage'>Sorry, but you are not authorized</div>"
            )
        elif cmd == _nagios.CMD_DEL_SVC_DOWNTIME:
            self.downtimes.pop(int(form["down_id"]))
            self.polls_at_delete.append(self.polls)
        return Response(200, b"<p>Your command request was successfully submitted to Nagios</p>")


class Net:
    """deploy's one Http: Nagios, else RT and the robot's registry."""

    def __init__(self, rt: FakeRt, nag: deploy.Http) -> None:
        self.rt, self.nag = rt, nag

    def __call__(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> Response:
        who = self.nag if urllib.parse.urlsplit(url).netloc == "nagios.example.org" else self.rt
        return who(method, url, headers, body)


# ------------------------------------------------------------------ a world, and how to drive it


class World:
    mode: str
    d: deploy.Deploy
    reg: FakeRegistry
    rt: FakeRt
    nag: FakeNagios
    net: Net
    host: StandIn
    hosts: _hosts.Hosts
    secrets: Path
    copy: str  # the /srv copy of the unit, absolute


@dataclasses.dataclass(frozen=True)
class Opts:
    """What one test changes about its world."""

    pyproject: str | None = None
    service: str = SERVICE
    unit: str = UNIT
    item: str | None = None
    registry: bytes | None = REGISTRY
    carries: tuple[str, ...] = ()
    unit_text: str = UNIT_TEXT


PLAIN = Opts()


@contextlib.contextmanager
def world(mode: str, opts: Opts = PLAIN) -> Iterator[World]:
    service, unit = opts.service, opts.unit
    w = World()
    w.mode, w.host = mode, standin(mode)
    w.host.reset(service, unit, opts.unit_text)
    w.copy = f"{w.host.srv}/{service}/config/{unit}"
    machine = _hosts.Host("web", "deploy@web.example.org", w.host.srv, carries=opts.carries)
    w.hosts = _hosts.Hosts(
        rt_url=RT_URL, rt_queue="Deploy", rt_robot="deployer", nagios_url=NAGIOS_URL,
        nagios_tz=TZ, hosts={"web": machine},
    )  # fmt: skip
    w.reg, w.rt = FakeRegistry(), FakeRt(opts.registry)
    clock = Clock()
    w.nag = FakeNagios(
        {f"ctr-{service}": {"http": 2, "container": 2}, "other.example.org": {"ping": 2}},
        lambda: T0 + clock.now,
    )
    w.net = Net(w.rt, w.nag)
    with tempfile.TemporaryDirectory() as tmp:
        root, w.secrets = Path(tmp), Path(tmp) / "secrets"
        text = ssh_pyproject(service, unit) if opts.pyproject is None else opts.pyproject
        (root / "pyproject.toml").write_text(text)
        w.secrets.mkdir()
        for name, secret in {"rt": "rt-token", "nagios": "sdlc:pw", "ssh": "key"}.items():
            (w.secrets / name).write_text(secret + "\n")
        w.d = deploy.Deploy(
            root, REPO, None, w.reg, http=w.net, hosts=lambda: w.hosts,
            timer=(clock.time, clock.sleep), item=opts.item,
            systemd=w.host.systemd, keep=w.host.keep, wall=lambda: T0 + clock.now,
        )  # fmt: skip
        w.d.shell = lambda _run, _machine: w.host
        yield w


def worlds(opts: Opts = PLAIN) -> Iterator[World]:
    for mode in modes():
        with world(mode, opts) as w:
            yield w


def per_host(opts: Opts = PLAIN) -> Callable[[Callable[[World], None]], Callable[[], None]]:
    """The test, once in each host the suite can stand up, its failure naming which."""

    def wrap(fn: Callable[[World], None]) -> Callable[[], None]:
        def each() -> None:
            for w in worlds(opts):
                try:
                    fn(w)
                except AssertionError as exc:
                    raise AssertionError(f"[{w.mode}] {exc}") from exc

        each.__name__, each.__doc__ = fn.__name__, fn.__doc__
        return each

    return wrap


def fresh(w: World) -> tuple[Run, io.StringIO]:
    out = io.StringIO()
    return Run("deploy", [], out=out, secrets_root=w.secrets, journal=Journal("deploy")), out


def launch(w: World, only: tuple[str, ...] | None = None) -> tuple[int, str]:
    """As bin/sdlc does: the plan's steps one at a time, each in a Run of its own, stopping at
    the first that is not a 0. Returns that exit and everything the steps said."""
    steps = deploy.ssh_steps(w.d)
    said = ""
    for line in plan("deploy", steps, None):
        name = line.split("\t")[0]
        if only is not None and name not in only:
            continue
        run, out = fresh(w)
        rc = run_steps(run, steps, only=name)
        said += out.getvalue()
        if rc != CLEAN:
            return rc, said
    return CLEAN, said


def go(w: World) -> tuple[int, str]:
    run, out = fresh(w)
    rc = run_steps(run, deploy.ssh_steps(w.d))
    return rc, out.getvalue()


def commit_copy(w: World, text: str) -> None:
    w.host.put(w.copy, text)
    w.host.git(w.host.srv, "add", "-A")
    w.host.git(w.host.srv, "commit", "-q", "-m", "edit")


def unit_at(w: World) -> str | None:
    return w.host.read(f"{w.host.systemd}/{UNIT}")


def running(w: World) -> str:
    return (w.host.read(f"{w.host.state}/running") or "").split("\t")[-1]


def touched(w: World) -> list[tuple[str, ...]]:
    """What the host's fakes were asked that changes it: none when nothing was done."""
    return [c for c in w.host.log() if c[0] == "systemctl" or c[:2] == ("podman", "pull")]


def ends(w: World, got: tuple[int, str], rc: int, *needles: str) -> None:
    assert got[0] == rc, f"[{w.mode}] exit {got[0]}, wanted {rc}: {got[1]}"
    for needle in needles:
        assert needle in got[1], f"[{w.mode}] {needle!r} not said: {got[1]}"


def stopped_line(text: str) -> str:
    return next(line for line in text.splitlines() if "STOPPED" in line)


# ------------------------------------------------------------------ the deploy


@per_host(Opts(item="a7"))
def test_a_release_is_pinned_installed_verified_recorded_and_announced(w: World) -> None:
    rc, text = launch(w)
    assert rc == CLEAN, text
    pinned = UNIT_TEXT.replace(OLD_DIGEST, DIGEST)
    assert unit_at(w) == pinned and w.host.read(w.copy) == pinned
    assert f"{IMAGE}-other:1" in pinned and running(w) == COMMIT
    msg = f"deploy {SERVICE} {VERSION} (a7)"
    assert w.host.git(w.host.srv, "log", "-1", "--format=%s") == msg
    assert w.host.git(w.host.remote, "log", "-1", "--format=%s", "main") == msg
    assert w.host.git(w.host.srv, "status", "--porcelain") == ""
    assert (w.host.read(f"{w.host.state}/tags") or "").split("\t")[0] == TAG
    assert w.host.read(f"{w.host.keep}/{UNIT}") == UNIT_TEXT
    assert w.host.read(f"{w.host.keep}/{UNIT}.revision") == OTHER
    assert w.host.read(f"{w.host.keep}/{UNIT}.image") == OLD_ID
    assert w.host.read(f"{w.host.keep}/{UNIT}.base") == w.host.git(
        w.host.srv, "rev-parse", "HEAD~1"
    )
    assert ("podman", "pull", "--quiet", "--", f"{IMAGE}@{DIGEST}") in w.host.log()
    kinds = [c for c, _ in w.nag.cmds]
    assert kinds == [SCHEDULE, DELETE, DELETE] and w.nag.downtimes == {}, w.nag.cmds
    scheduled = w.nag.cmds[0][1]
    assert scheduled["host"] == f"ctr-{SERVICE}" and scheduled["com_author"] == "sdlc"
    assert scheduled["com_data"] == COMMENT and scheduled["fixed"] == "1"
    last = json.loads(text.strip().splitlines()[-1])
    assert last == {
        "repo": REPO, "version": VERSION, "commit": COMMIT, "digest": DIGEST,
        "service": SERVICE, "host": "web",
    }  # fmt: skip


@per_host()
def test_a_failed_health_check_puts_the_old_pin_back_and_is_a_1(w: World) -> None:
    w.host.put(f"{w.host.state}/health/{COMMIT}", "500")
    rc, text = launch(w)
    ends(w, (rc, text), FOUND, "did not come up", "rolled back")
    assert unit_at(w) == KEPT_TEXT and w.host.read(w.copy) == UNIT_TEXT
    assert w.host.git(w.host.srv, "status", "--porcelain") == ""
    assert w.host.git(w.host.srv, "log", "--format=%s") == "seed"
    assert w.host.git(w.host.remote, "log", "--format=%s", "main") == "seed"
    assert running(w) == OTHER and "record" not in text.replace("recorded", "")
    assert w.nag.downtimes == {}, "a rollback that came back ends the downtime"
    assert (w.host.read(f"{w.host.state}/tags") or "").startswith(TAG)


@per_host()
def test_a_healthy_rollback_whose_downtime_will_not_end_is_still_a_1(w: World) -> None:
    w.host.put(f"{w.host.state}/health/{COMMIT}", "500")
    w.nag.refuse_delete = True
    rc, text = launch(w)
    ends(w, (rc, text), FOUND, "did not come up", "rolled back", "runs out by itself")
    assert BROKEN not in text, text
    assert unit_at(w) == KEPT_TEXT and running(w) == OTHER
    assert len(w.nag.downtimes) == WINDOWS, "the downtime it could not end is left to run out"


@per_host()
def test_a_rollback_that_is_unhealthy_too_is_a_2_that_names_the_host(w: World) -> None:
    for revision in (COMMIT, OTHER):
        w.host.put(f"{w.host.state}/health/{revision}", "500")
    rc, text = launch(w)
    ends(w, (rc, text), CANNOT_RUN, "after: ")
    assert BROKEN in stopped_line(text), text
    assert len(w.nag.downtimes) == WINDOWS and w.nag.cmds[-1][0] == SCHEDULE


@per_host()
def test_a_restart_that_fails_is_rolled_back_and_a_2_when_it_cannot_come_back(w: World) -> None:
    w.host.put(f"{w.host.state}/fail-restart", "")
    rc, text = launch(w)
    ends(w, (rc, text), CANNOT_RUN)
    assert BROKEN in stopped_line(text) and "Job for" in text, text


@per_host()
def test_nagios_that_still_says_critical_leaves_the_downtime_and_is_a_1(w: World) -> None:
    w.nag.hosts[f"ctr-{SERVICE}"]["http"] = 16
    ends(w, launch(w), FOUND, f"ctr-{SERVICE} / http: CRITICAL", "left in place")
    assert unit_at(w) == UNIT_TEXT.replace(OLD_DIGEST, DIGEST) and len(w.nag.downtimes) == WINDOWS


def test_a_resume_repeats_no_work_and_never_keeps_the_new_revision_as_the_way_back() -> None:
    for w in worlds():
        ends(w, launch(w, only=("resolve", "guard", "announce", "keep", "install")), CLEAN)
        before = w.host.log()
        rc, text = go(w)
        ends(w, (rc, text), CLEAN)
        for name in ("announce", "keep", "install"):
            assert f"== {name}: already done" in text, text
        assert "== verify\n" in text and "== record\n" in text, text
        assert [c for c in w.host.log() if c[:2] == ("podman", "tag")] == [
            c for c in before if c[:2] == ("podman", "tag")
        ]
        assert (w.host.read(f"{w.host.state}/tags") or "").count("\n") == 1
        # After a whole success: keep, install and record find their work done; announce and
        # clear see no window of this deploy's, so they open one and end it (net nothing held).
        full = go(w)
        ends(w, full, CLEAN)
        for name in ("keep", "install", "record"):
            assert f"== {name}: already done" in full[1], f"[{w.mode}] {full[1]}"
        assert "== verify: already done" in full[1], f"[{w.mode}] {full[1]}"
        assert w.nag.downtimes == {}, f"[{w.mode}] {full[1]}"
        assert (w.host.read(f"{w.host.state}/tags") or "").count("\n") == 1


# ------------------------------------------------------------------ refusals and could-nots


def _commit_twice(w: World) -> None:
    commit_copy(w, UNIT_TEXT + f"# also {IMAGE}:1\n")


def _commit_none(w: World) -> None:
    commit_copy(w, "[Service]\nExecStart=/usr/bin/true\n")


def _unsigned(w: World) -> None:
    w.reg.cosign = proc(1, err="Error: no signatures found")


def _mislabelled(w: World) -> None:
    w.reg.images[VERSION] = (DIGEST, {deploy.REVISION: "c" * 40})


REFUSALS: dict[str, tuple[Opts, Callable[[World], None], str]] = {
    "no deploy table": (Opts(pyproject=""), lambda _w: None, "declares no [tool.sdlc.deploy]"),
    "unsigned": (Opts(), _unsigned, "not signed by the fleet's release key"),
    "revision mismatch": (Opts(), _mislabelled, "is not that release's image"),
    "robot's service": (Opts(registry=ROBOTS), lambda _w: None, "one deployer per service"),
    "carries the connection": (Opts(carries=(SERVICE,)), lambda _w: None, "carries this machine"),
    "robot ticket in flight": (
        Opts(), lambda w: w.rt.add("open", service=SERVICE), "RT#100 is a deploy robot ticket",
    ),
    "uncommitted copy": (
        Opts(),
        lambda w: w.host.put(w.copy, UNIT_TEXT + "# mine\n"),
        "has a change git does not hold",
    ),
    "image named twice": (Opts(), _commit_twice, "names quay.io/crunchtools/demo 2 times"),
    "image named never": (Opts(), _commit_none, "names quay.io/crunchtools/demo 0 times"),
}  # fmt: skip


def test_each_refusal_is_a_1_and_leaves_the_host_as_it_was() -> None:
    for case, (opts, tweak, said) in REFUSALS.items():
        for w in worlds(opts):
            tweak(w)
            got = launch(w)
            ends(w, got, FOUND, said)
            assert not touched(w), f"[{w.mode}] {case}: {touched(w)}"
            assert unit_at(w) == UNIT_TEXT and running(w) == OTHER, f"[{w.mode}] {case}"
            assert w.host.git(w.host.srv, "log", "--format=%s").count("\n") <= 1, case


def _forget_the_role(w: World) -> None:
    w.hosts = dataclasses.replace(w.hosts, hosts={})


def _no_zone(w: World) -> None:
    w.hosts = dataclasses.replace(w.hosts, nagios_tz=None)


def _bad_zone(w: World) -> None:
    w.hosts = dataclasses.replace(w.hosts, nagios_tz="Mars/Olympus")


COULD_NOTS: dict[str, tuple[Opts, Callable[[World], None], str]] = {
    "registry unreadable": (Opts(registry=None), lambda _w: None, "robot's registry could not be"),
    "nagios knows neither": (
        Opts(), lambda w: w.nag.hosts.clear(), f"Nagios knows neither ctr-{SERVICE} nor {SERVICE}",
    ),
    "role missing": (Opts(), _forget_the_role, "names no [host.web]"),
    "nagios.tz missing": (Opts(), _no_zone, "names no nagios.tz"),
    "nagios.tz wrong": (Opts(), _bad_zone, "is not a time zone"),
}  # fmt: skip


def test_each_could_not_run_is_a_2_before_the_host_or_nagios_is_changed() -> None:
    early = ("registry unreadable", "role missing")  # these stop before any host command
    for case, (opts, tweak, said) in COULD_NOTS.items():
        for w in worlds(opts):
            tweak(w)
            ends(w, launch(w), CANNOT_RUN, said)
            assert not touched(w) and w.nag.cmds == [], f"[{w.mode}] {case}"
            assert case not in early or w.host.sent == [], f"[{w.mode}] {case}"


# ------------------------------------------------------------------ nothing a repo says is shell


def test_a_config_that_tries_to_be_shell_is_a_2_before_any_host_command() -> None:
    for mode in modes():
        marker = f"{standin(mode).state}/pwned"  # the file an injection would make
        tries = {
            "path ;": ssh_pyproject(path=f"/x;touch {marker}"),
            "path $()": ssh_pyproject(path="/x$(id)"),
            "path `": ssh_pyproject(path="/x`id`"),
            "unit ;": ssh_pyproject(unit="x.service;reboot"),
            "unit $()": ssh_pyproject(unit="$(id).service"),
            "service ;": ssh_pyproject(service="x;reboot"),
        }
        for case, pyproject in tries.items():
            with world(mode, Opts(pyproject=pyproject)) as w:
                ends(w, go(w), CANNOT_RUN, "[tool.sdlc.deploy]")
                assert w.host.sent == [] and not w.host.log(), f"[{mode}] {case}"
                assert w.host.read(marker) is None, f"[{mode}] {case}"


def test_what_sdlc_builds_reaches_the_host_as_the_same_words() -> None:
    service, unit = "d.m-o_1.example.org", "d@m-1.service"
    for mode in modes():
        marker = f"{standin(mode).state}/pwned"
        item = f"a7$(touch {marker}); id"  # as `--item` would never let through: it is data anyway
        with world(mode, Opts(service=service, unit=unit, item=item)) as w:
            rc, text = launch(w)
            assert rc == CLEAN, f"[{mode}] {text}"
            sent = {(Path(argv[0]).name, *argv[1:]) for argv in w.host.sent}
            logged = w.host.log()
            assert len(logged) >= MIN_LOGGED and set(logged) <= sent, (
                f"[{mode}] {set(logged) - sent}"
            )
            assert ("systemctl", "restart", "--", unit) in logged
            assert w.host.read(marker) is None, f"[{mode}] the item ran"
            subject = w.host.git(w.host.srv, "log", "-1", "--format=%s")
            assert subject == f"deploy {service} {VERSION} ({item})", f"[{mode}] {subject}"


def test_pin_rewrites_the_one_reference_in_any_form_and_refuses_any_other_count() -> None:
    new = f"{IMAGE}@{DIGEST}"
    forms = {
        f"ExecStart=podman run --rm {IMAGE}:1.2.2\n": f"ExecStart=podman run --rm {new}\n",
        f"Image={IMAGE}@{OLD_DIGEST}\n": f"Image={new}\n",
        f"Image={IMAGE}:1.2@{OLD_DIGEST}\n": f"Image={new}\n",
        f"podman run {IMAGE} --x\n": f"podman run {new} --x\n",
        f"podman rmi {IMAGE}-other:1\nrun {IMAGE}:1\n": f"podman rmi {IMAGE}-other:1\nrun {new}\n",
    }
    for text, want in forms.items():
        assert _remote.point(text, IMAGE, f"{IMAGE}@{DIGEST}") == want, text
        assert _remote.pins(want, IMAGE, DIGEST) and not _remote.pins(text, IMAGE, DIGEST)
    assert not _remote.pins(None, IMAGE, DIGEST)
    for text, count in ((f"run {IMAGE}-other:1\n", 0), (f"{IMAGE}:1\n{IMAGE}:2\n", 2)):
        assert f"{count} times" in raises(
            RefusedError, lambda t=text: _remote.point(t, IMAGE, f"{IMAGE}@{DIGEST}")
        )


# ------------------------------------------------------------------ the steps, and the hosts file


def test_via_picks_the_ssh_steps_and_each_declares_only_the_credential_it_reads() -> None:
    for w in worlds():
        assert deploy.via(w.d.root) == "ssh"
        names = [s.name for s in deploy.steps(w.d)]
        assert names == [s.name for s in deploy.ssh_steps(w.d)] and "ticket" not in names
        want = {"resolve": "", "guard": "rt", "keep": "ssh", "announce": "nagios",
                "install": "ssh,nagios", "verify": "ssh,nagios", "record": "ssh",
                "clear": "nagios"}  # fmt: skip
        got = dict(line.split("\t") for line in plan("deploy", deploy.steps(w.d), None))
        assert got == want and list(got) == list(want), got
        (w.d.root / "pyproject.toml").write_text(ssh_pyproject().replace('"ssh"', '"robot"'))
        assert deploy.via(w.d.root) == "robot" and deploy.steps(w.d)[1].name == "ticket"
        break


HOSTS_TOML = f"""[rt]
url = "{RT_URL}"
queue = "Deploy"
robot = "deployer"

[nagios]
url = "{NAGIOS_URL}"
tz = "{TZ}"

[host.web]
ssh = "deploy@web.example.org"
srv = "/srv"
port = 2222
hostkey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleKeyExampleKeyExampleKeyExampleKeyEx"
carries = ["gateway.example.org", "proxy.example.org"]
"""


def load(text: str) -> _hosts.Hosts:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "hosts.toml"
        path.write_text(text)
        path.chmod(0o600)
        return _hosts.load(path)


def test_the_hosts_file_names_nagios_and_each_hosts_port_key_and_carried_services() -> None:
    got = load(HOSTS_TOML)
    assert (got.need("nagios.url"), got.need("nagios.tz")) == (NAGIOS_URL, TZ)
    web = got.host("web")
    assert web.port == PORT and web.srv == "/srv" and web.ssh == "deploy@web.example.org"
    assert web.hostkey is not None and web.hostkey.startswith("ssh-ed25519 AAAA")
    assert web.carries == ("gateway.example.org", "proxy.example.org")
    head = HOSTS_TOML.split("[nagios]", maxsplit=1)[0]
    bare = load(head + '[host.db]\nssh = "db"\nsrv = "/srv"\n')
    assert bare.host("db").hostkey is None and bare.host("db").carries == ()
    assert "nagios.url" in raises(CannotRunError, lambda: bare.need("nagios.url"))


def test_the_hosts_file_refuses_a_bad_key_port_carries_and_unknown_nagios_key() -> None:
    key = HOSTS_TOML.split('hostkey = "')[1].split('"', maxsplit=1)[0]
    bad = {
        "hostkey": HOSTS_TOML.replace(key, "ssh-dss AAAA"),
        "hostkey options": HOSTS_TOML.replace(key, f'{key}" ; touch x #'),
        "port 0": HOSTS_TOML.replace("2222", "0"),
        "port high": HOSTS_TOML.replace("2222", "65536"),
        "carries -x": HOSTS_TOML.replace('"proxy.example.org"', '"-x"'),
        "nagios key": HOSTS_TOML.replace("[nagios]\n", '[nagios]\nuser = "sdlc"\n'),
        "nagios url": HOSTS_TOML.replace(NAGIOS_URL, "http://nagios.example.org"),
        "nagios tz": HOSTS_TOML.replace(f'"{TZ}"', '"not a zone"'),
    }
    for case, text in bad.items():
        raises(CannotRunError, lambda t=text: load(t))
        assert case


def test_ssh_trusts_only_the_pinned_host_key_and_holds_its_key_only_in_an_agent() -> None:
    """The real transport: no ~/.ssh, the pinned key under an alias, the key only in an agent."""
    with tempfile.TemporaryDirectory() as tmp:
        key_file = Path(tmp) / "id"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "throwaway", "-f", str(key_file)],
            check=True,
        )  # a missing ssh-keygen fails the test: it is in the image
        key = key_file.read_text()
        fingerprint = subprocess.run(
            ["ssh-keygen", "-l", "-f", f"{key_file}.pub"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()[1]
        bin_dir, seen = Path(tmp) / "bin", Path(tmp) / "seen"
        bin_dir.mkdir()
        fake = bin_dir / "ssh"
        out = shlex.quote(str(seen))
        fake.write_text(
            "#!/bin/sh\n"
            f'for a; do printf "%s\\n" "$a"; done > {out}\n'
            'for a; do case $a in UserKnownHostsFile=*) cat "${a#*=}" >> '
            f"{out}.known ;; IdentityAgent=*) s=${{a#*=}} ;; esac; done\n"
            f"SSH_AUTH_SOCK=$s ssh-add -l > {out}.held 2>&1\n"
            'exit "${SSH_EXIT:-0}"\n'
        )
        fake.chmod(0o755)
        host_key = "ssh-ed25519 AAAA"
        ssh = _remote.Ssh("deploy@web.example.org", 2222, key, host_key, "web")
        with mock_env({**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}):
            assert ssh(["cat", "--", "/srv/a b"], 10).returncode == 0
            words = seen.read_text().splitlines()
            assert words[-3:] == ["--", "deploy@web.example.org", "cat -- '/srv/a b'"], words
            for opt in ("BatchMode=yes", "StrictHostKeyChecking=yes", "IdentityFile=none",
                        "GlobalKnownHostsFile=/dev/null", "HostKeyAlias=sdlc-web"):  # fmt: skip
                assert opt in words, opt
            assert "-i" not in words and "IdentitiesOnly=yes" not in words, words
            assert words[words.index("-F") + 1] == "/dev/null"
            assert words[words.index("-p") + 1] == "2222"
            assert Path(f"{seen}.known").read_text() == f"sdlc-web {host_key}\n"
            assert fingerprint in Path(f"{seen}.held").read_text(), "the agent holds the key"
            sock = next(w.split("=", 1)[1] for w in words if w.startswith("IdentityAgent="))
            for word in words:
                assert key.strip() not in word and str(key_file) not in word, word
                assert not Path(word).is_file() or word == "/dev/null", word
            assert not Path(sock).exists(), "the agent's socket is gone"
            gone = subprocess.run(
                ["ssh-add", "-l"], env={**os.environ, "SSH_AUTH_SOCK": sock},
                capture_output=True, check=False,
            )  # fmt: skip
            assert gone.returncode != 0, "the agent is stopped"
            os.environ["SSH_EXIT"] = "255"
            raises(CannotRunError, lambda: ssh(["true"], 10))
            del os.environ["SSH_EXIT"]
            bad = _remote.Ssh("deploy@web.example.org", None, "not a key", host_key, "web")
            assert "not a private key" in raises(CannotRunError, lambda: bad(["true"], 10))


@contextlib.contextmanager
def mock_env(env: Mapping[str, str]) -> Iterator[None]:
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_the_explicit_nagios_hosts_get_the_downtime_and_it_ends_there() -> None:
    named = ("a.example.org", "b.example.org")
    for mode in modes():
        with world(mode, Opts(pyproject=ssh_pyproject(nagios=named))) as w:
            for name in named:
                w.nag.hosts[name] = {"http": 2}
            ends(w, launch(w), CLEAN)
            hosts = [f["host"] for c, f in w.nag.cmds if c == SCHEDULE]
            assert hosts == list(named), f"[{mode}] {hosts}"
            assert [c for c, _ in w.nag.cmds].count(DELETE) == len(named), f"[{mode}] {w.nag.cmds}"
            assert w.nag.downtimes == {}, mode
        with world(mode, Opts(pyproject=ssh_pyproject(nagios=(named[0], "gone.example.org")))) as w:
            w.nag.hosts[named[0]] = {"http": 2}
            ends(w, launch(w), CANNOT_RUN, "Nagios knows no host gone.example.org")
            assert w.nag.cmds == [] and not touched(w), mode


def _nagios_says(answer: Response) -> Callable[[str], _nagios.Nagios]:
    def make(credential: str) -> _nagios.Nagios:
        return _nagios.Nagios(NAGIOS_URL, TZ, credential, lambda *_a: answer)

    return make


def _status(doc: object) -> Response:
    return Response(200, json.dumps(doc).encode())


def test_nagios_that_answers_wrongly_is_a_2_naming_what_it_said() -> None:
    ok = {"type_code": 0}
    reads = {
        "a 500": (Response(500, b""), "answered 500"),
        "not JSON": (Response(200, b"<html>login</html>"), "no JSON"),
        "refused": (_status({"result": {"type_code": 1, "message": "bad query"}}), "bad query"),
        "no result": (_status({"data": {}}), "no result"),
        "no data": (_status({"result": ok}), "has no data"),
        "data a list": (_status({"result": ok, "data": []}), "has no data"),
        "hostlist a list": (_status({"result": ok, "data": {"hostlist": []}}), "not a table"),
    }
    for case, (answer, said) in reads.items():
        msg = raises(CannotRunError, lambda a=answer: _nagios_says(a)("sdlc:pw").hosts())
        assert said in msg, f"{case}: {msg}"
    msg = raises(
        CannotRunError,
        lambda: _nagios_says(Response(200, b"Error: not authorized"))("sdlc:pw").schedule(
            f"ctr-{SERVICE}", 60, COMMENT
        ),
    )
    assert "did not take command" in msg, msg
    listed = _status({"result": {"type_code": 0}, "data": {"servicelist": {"h": {"x": 2}}}})
    msg = raises(CannotRunError, lambda: _nagios_says(listed)("sdlc:pw").states("h"))
    assert "no status and last check" in msg, msg
    for credential in ("nocolon", ":pw", "sdlc:"):
        msg = raises(CannotRunError, lambda c=credential: _nagios_says(_status({}))(c).hosts())
        assert "user:password" in msg, credential


def test_nagios_that_answers_500_during_announce_is_a_2_before_the_host_is_changed() -> None:
    for w in worlds():
        w.net.nag = lambda *_a: Response(500, b"")
        ends(w, launch(w), CANNOT_RUN, "Nagios answered 500")
        assert not touched(w) and w.nag.cmds == [], w.mode


# ------------------------------------------------------------------ what review found


def test_a_rerun_after_the_record_is_pushed_never_rolls_the_record_back() -> None:
    rel = f"{SERVICE}/config/{UNIT}"
    pinned = UNIT_TEXT.replace(OLD_DIGEST, DIGEST)
    for w in worlds():
        w.nag.hosts[f"ctr-{SERVICE}"]["http"] = 16  # made and recorded; Nagios will not say OK
        ends(w, launch(w), FOUND, "CRITICAL")
        assert w.host.git(w.host.srv, "log", "-1", "--format=%s").startswith("deploy ")
        w.nag.hosts[f"ctr-{SERVICE}"]["http"] = 2
        w.host.put(f"{w.host.state}/health/{COMMIT}", "500")  # and now it looks unhealthy
        rc, text = go(w)
        ends(w, (rc, text), CLEAN, "== verify: already done")
        assert "rolled back" not in text and unit_at(w) == pinned, f"[{w.mode}] {text}"
        assert w.host.git(w.host.srv, "show", f"HEAD:{rel}") == pinned.strip(), w.mode


def test_a_rollback_after_the_record_was_pushed_reverts_the_record_with_a_commit() -> None:
    rel = f"{SERVICE}/config/{UNIT}"
    for w in worlds():
        ends(w, launch(w), CLEAN)
        install = next(s for s in deploy.ssh_steps(w.d) if s.name == "install")
        assert install.undo is not None
        run, _out = fresh(w)
        run.current, run.declared = install.name, install.needs
        install.undo(run)
        said = f"rollback {SERVICE} to {OTHER[:12]}"
        assert w.host.git(w.host.srv, "log", "-1", "--format=%s") == said, w.mode
        assert w.host.git(w.host.remote, "log", "-1", "--format=%s", "main") == said, w.mode
        assert w.host.git(w.host.srv, "show", f"HEAD:{rel}") == UNIT_TEXT.strip(), w.mode
        assert w.host.git(w.host.srv, "status", "--porcelain") == "", w.mode
        assert unit_at(w) == KEPT_TEXT and running(w) == OTHER, w.mode


def test_nothing_is_announced_for_a_refusal_and_a_rollback_ends_the_downtime() -> None:
    for w in worlds():
        w.host.put(w.copy, UNIT_TEXT + "# mine\n")
        ends(w, launch(w), FOUND, "has a change git does not hold")
        assert w.nag.cmds == [], w.mode
    for w in worlds():
        w.host.sh(f"rm -f {shlex.quote(w.host.state)}/running")
        ends(w, launch(w), FOUND, "no container")
        assert w.nag.cmds == [], w.mode
    for w in worlds():
        w.host.put(f"{w.host.state}/health/{COMMIT}", "500")
        ends(w, launch(w), FOUND, "rolled back", "downtime window(s) ended")
        assert [c for c, _ in w.nag.cmds] == [SCHEDULE, DELETE, DELETE], w.mode
        assert w.nag.downtimes == {}, w.mode


def test_a_rebuild_of_the_same_commit_is_not_the_release_and_is_rolled_back() -> None:
    for w in worlds():
        w.host.put(f"{w.host.state}/ids/imgrebuilt", COMMIT)  # the same label...
        w.host.put(f"{w.host.state}/override/{NEW_ID}", "imgrebuilt")  # ...on another image
        ends(w, launch(w), FOUND, f"runs image imgrebuilt, not {NEW_ID}", "rolled back")
        assert (w.host.read(f"{w.host.state}/running") or "").startswith(OLD_ID), w.mode
        assert unit_at(w) == KEPT_TEXT, w.mode


def test_a_rollback_runs_the_kept_image_though_the_saved_unit_names_a_moved_tag() -> None:
    moved = UNIT_TEXT.replace(f"{IMAGE}@{OLD_DIGEST}", f"{IMAGE}:1.2.2")
    for w in worlds(Opts(unit_text=moved)):
        w.host.put(f"{w.host.state}/ref/quay.io_crunchtools_demo_1.2.2", NEW_ID)  # --pull=newer
        w.host.put(f"{w.host.state}/health/{COMMIT}", "500")
        ends(w, launch(w), FOUND, "rolled back")
        assert (w.host.read(f"{w.host.state}/running") or "").startswith(OLD_ID), w.mode
        assert unit_at(w) == moved.replace(f"{IMAGE}:1.2.2", TAG), w.mode


def test_nagios_checks_from_before_the_deploy_do_not_end_the_downtime() -> None:
    for w in worlds():
        w.nag.stale_polls = STALE  # OK, but last checked before clear began
        ends(w, launch(w), CLEAN)
        assert w.nag.polls_at_delete and w.nag.polls_at_delete[0] > STALE, (w.mode, w.nag.polls)
        assert w.nag.downtimes == {}, w.mode
    for w in worlds():
        w.nag.never = True
        ends(w, launch(w), FOUND, "not checked since the deploy", "left in place")
        assert len(w.nag.downtimes) == WINDOWS and DELETE not in [c for c, _ in w.nag.cmds]


class Boom:
    """The host's shell, until the rollback's `git checkout`, which raises what it is given."""

    def __init__(self, host: StandIn, exc: BaseException) -> None:
        self.host, self.exc = host, exc

    def __call__(self, argv: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
        if "checkout" in argv:
            raise self.exc
        return self.host(argv, timeout)


def arm(w: World, exc: BaseException) -> None:
    boom = Boom(w.host, exc)
    w.d.shell = lambda _run, _machine: boom


class Stubborn:
    """A Popen that will not stop."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def terminate(self) -> None:
        self.calls.append("terminate")

    def kill(self) -> None:
        self.calls.append("kill")

    def wait(self, timeout: float) -> int:
        self.calls.append("wait")
        raise subprocess.TimeoutExpired("ssh-agent", timeout)


def enter(manager: contextlib.AbstractContextManager[None]) -> None:
    with manager:
        pass


def test_a_rollback_stopped_by_anything_at_all_is_host_left_broken() -> None:
    for exc in (subprocess.TimeoutExpired(["git"], 5), RuntimeError("boom")):
        for w in worlds():
            w.host.put(f"{w.host.state}/health/{COMMIT}", "500")
            arm(w, exc)
            rc, text = launch(w)
            ends(w, (rc, text), CANNOT_RUN)
            assert BROKEN in stopped_line(text), f"[{w.mode}] {text}"
            assert w.nag.downtimes, f"[{w.mode}] the downtime stays"


def test_an_agent_that_will_not_stop_is_killed_and_ssh_add_timing_out_is_a_2() -> None:
    stubborn = Stubborn()
    _remote._stop(cast("subprocess.Popen[bytes]", stubborn))
    assert stubborn.calls == ["terminate", "wait", "kill", "wait"], stubborn.calls
    with tempfile.TemporaryDirectory() as tmp:
        timeout = subprocess.TimeoutExpired("ssh-add", 10)
        with mock.patch.object(_remote.subprocess, "run", side_effect=timeout):
            msg = raises(CannotRunError, lambda: enter(_remote._agent(Path(tmp) / "agent", "k")))
        assert "ssh-add could not load" in msg, msg


def main() -> int:
    tests = {n: f for n, f in globals().items() if n.startswith("test_") and callable(f)}
    failed = 0
    try:
        modes()
        for name, fn in tests.items():
            try:
                fn()
            except Exception as exc:
                failed += 1
                print(f"FAIL {name}: {type(exc).__name__}: {exc}")
            else:
                print(f"ok   {name}")
    finally:
        close_hosts()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
