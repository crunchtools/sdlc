"""The machine's hosts file: where a lifecycle command deploys and what it holds.

A repo declares what it deploys and names a host by its role; the machine
running the command maps the role to a machine in
`~/.config/sdlc/hosts.toml`, which is never committed (constitution P2, P3).
bin/sdlc mounts it read-only at _mounts.HOSTS, and this reads it:

    [desk]
    url = "https://desk.example.org"

    [rt]
    url = "https://rt.example.org"
    queue = "Deploy"
    robot = "deployer"              # the RT user the deploy robot comments as

    [host.web]                      # the role [tool.sdlc.deploy] names
    ssh = "deploy@web.example.org"  # an ssh_config alias works too
    srv = "/srv"

    [secrets]                       # where the machine's secret store decrypts each
    github = "<the file the secret store decrypts it to>"

It names where each credential is, never a credential itself, and it must be
mode 0600 all the same: it maps the fleet. Every value is checked here, because
each one lands in an ssh argv, a podman -v or a URL: anything outside the
shape is a 2 naming the key. No file at all is a machine without one, and reads
as empty; a command that needs a key then says which.
"""

from __future__ import annotations

import re
import stat
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from sdlc_jobs._core import CannotRunError
from sdlc_jobs.life import _mounts

SECRET_NAMES = ("github", "desk", "rt")

_URL = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?")
_QUEUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]*")
# An RT user name: what the deploy robot's own comments carry as their creator.
_RT_USER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]*")
_ROLE = re.compile(r"[a-z][a-z0-9-]*")
# A user@host or an ssh_config alias. Never a leading '-': ssh would read it as
# an option, and `-oProxyCommand=` runs anything.
_SSH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(@[A-Za-z0-9_][A-Za-z0-9_.-]*)?")
# An absolute path with nothing a podman -v would split on (':' ','), no space
# and no '..'.
_PATH = re.compile(r"/[A-Za-z0-9._@+-]+(/[A-Za-z0-9._@+-]+)*|/")


@dataclass(frozen=True)
class Host:
    role: str
    ssh: str
    srv: str


@dataclass(frozen=True)
class Hosts:
    where: str = str(_mounts.HOSTS)
    desk_url: str | None = None
    rt_url: str | None = None
    rt_queue: str | None = None
    # The RT user the deploy robot writes as: only that user's comment proves
    # a deploy, so `sdlc deploy` needs it before it files anything.
    rt_robot: str | None = None
    hosts: Mapping[str, Host] = field(default_factory=dict)
    # Where each credential's file is, by name: paths, never a credential.
    files: Mapping[str, str] = field(default_factory=dict)

    def host(self, role: str) -> Host:
        """The machine `role` names here, or a 2 naming the missing table."""
        if role not in self.hosts:
            raise CannotRunError(f"{self.where} names no [host.{role}]")
        return self.hosts[role]

    def need(self, key: str) -> str:
        """desk.url, rt.url, rt.queue or rt.robot, or a 2 naming the missing key."""
        value = {
            "desk.url": self.desk_url,
            "rt.url": self.rt_url,
            "rt.queue": self.rt_queue,
            "rt.robot": self.rt_robot,
        }.get(key)
        if value is None:
            raise CannotRunError(f"{self.where} names no {key}")
        return value


def _table(
    doc: Mapping[str, object], key: str, allowed: tuple[str, ...], where: str
) -> dict[str, object]:
    value = doc.get(key, {})
    if not isinstance(value, dict):
        raise CannotRunError(f"{where}: [{key}] is not a table")
    extra = sorted(set(value) - set(allowed))
    if extra:
        raise CannotRunError(
            f"{where}: [{key}] has keys this sdlc does not know: {', '.join(extra)}"
        )
    return value


def _value(
    table: Mapping[str, object], key: str, shape: re.Pattern[str], label: str, where: str
) -> str | None:
    value = table.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not shape.fullmatch(value) or "/../" in f"{value}/":
        raise CannotRunError(f"{where}: {label} is not the shape it must be: {value!r}")
    return value


def _trusted_text(path: Path) -> str | None:
    """The file's text; None when there is none; a 2 when it is not 0600 and regular."""
    where = str(path)
    try:
        st = path.stat()
    except FileNotFoundError:
        # A link to nothing is a hosts file that went missing, not a machine without one.
        if path.is_symlink():
            raise CannotRunError(f"{where} is a link to nothing") from None
        return None
    except OSError as exc:
        raise CannotRunError(f"{where} cannot be read: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise CannotRunError(f"{where} is not a regular file")
    if st.st_mode & 0o077:
        raise CannotRunError(
            f"{where} is mode {stat.S_IMODE(st.st_mode):04o}; it maps the fleet and names "
            f"where its credentials are, so it must be 0600 (chmod 600 it)"
        )
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        raise CannotRunError(f"{where} cannot be read: {exc}") from exc


def _roles(doc: Mapping[str, object], where: str) -> dict[str, Host]:
    roles = doc.get("host", {})
    if not isinstance(roles, dict):
        raise CannotRunError(f"{where}: [host] is not a table of roles")
    hosts: dict[str, Host] = {}
    for role in roles:
        if not _ROLE.fullmatch(role):
            raise CannotRunError(f"{where}: [host.{role}] is not a role name")
        table = _table(roles, role, ("ssh", "srv"), where)
        ssh = _value(table, "ssh", _SSH, f"host.{role}.ssh", where)
        srv = _value(table, "srv", _PATH, f"host.{role}.srv", where)
        if ssh is None or srv is None:
            raise CannotRunError(f"{where}: [host.{role}] needs both ssh and srv")
        hosts[role] = Host(role, ssh, srv)
    return hosts


def load(path: Path | None = None) -> Hosts:
    """The hosts file at `path` (_mounts.HOSTS); empty when there is none; a 2 if untrusted."""
    path = path or _mounts.HOSTS
    where = str(path)
    text = _trusted_text(path)
    if text is None:
        return Hosts(where=where)
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise CannotRunError(f"{where} does not parse: {exc}") from exc
    extra = sorted(set(doc) - {"desk", "rt", "host", "secrets"})
    if extra:
        raise CannotRunError(f"{where} has tables this sdlc does not know: {', '.join(extra)}")
    desk = _table(doc, "desk", ("url",), where)
    rt = _table(doc, "rt", ("url", "queue", "robot"), where)
    files = _table(doc, "secrets", SECRET_NAMES, where)
    return Hosts(
        where=where,
        desk_url=_value(desk, "url", _URL, "desk.url", where),
        rt_url=_value(rt, "url", _URL, "rt.url", where),
        rt_queue=_value(rt, "queue", _QUEUE, "rt.queue", where),
        rt_robot=_value(rt, "robot", _RT_USER, "rt.robot", where),
        hosts=_roles(doc, where),
        files={n: _value(files, n, _PATH, f"secrets.{n}", where) or "" for n in files},
    )
