"""`sdlc vibe`: try an idea in a running build, then keep it or throw it away.

docs/lifecycle.md is the design. bin/sdlc owns everything that needs the host
-- the branch, `podman build`, `podman run`, the commit hook on promote -- and
asks this module, in the image, what to do. This module owns the names and the
repo's `[tool.sdlc.vibe]` table, so the host never reads TOML and a repo's
config never reaches the host as anything but checked words.

    [tool.sdlc.vibe]
    ports = [8080, "9000:80"]     # each published on 127.0.0.1, and only there
    env = { LOG_LEVEL = "debug" } # -e KEY=VALUE: committed config, never a secret
    args = ["serve"]              # after the image: the container's arguments
    network = true                # false: --network none, and no ports
    containerfile = "Containerfile"
    context = "."

Parameters, never podman options: a vibe runs on a developer's machine with
their ports, so nothing a repo writes can add `--network host`, a bind mount, a
capability or a port on any address but loopback. A port written as
`0.0.0.0:8080:80`, or any address but 127.0.0.1, is refused as any malformed
config is: the command cannot run (2), at the next commit as well as here.

The network is the machine's default, or `none`. The default is not trusted:
a containers.conf saying `netns = "host"` -- a nested seat's does -- puts a
container on the host's network, where podman drops `-p` and the app listens
on every address, so bin/sdlc reads the created container's network and port
bindings back before it starts it. (Naming `private` instead is no fix: podman
discards every port mapping under it.)

`sdlc life vibe <action> <name> [<branch>]` prints the plan, one `key TAB value` per
line; an argv value is its words joined by the unit separator:

    branch     vibe/<name>
    image      localhost/<repo>:vibe-<name>
    container  <repo>-vibe-<name>
    build      podman build ... (start, up)
    run        podman create ... -- <image> [args] (start, up): bin/sdlc
               checks the container is not on the host's network, then starts it
    reach      http://127.0.0.1:<port>/, one per port (start, up)
    target     the branch promote renames to (promote)
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from sdlc_jobs._core import tool_sdlc

CANNOT_RUN = 2
UNIT_SEPARATOR = "\x1f"
FORBIDDEN = ("\t", "\n", "\r", UNIT_SEPARATOR, "\x1a")
LOOPBACK = "127.0.0.1"

ACTIONS = ("start", "up", "promote", "discard")
KEYS = ("ports", "env", "args", "network", "containerfile", "context")
# Short enough that `<repo>-vibe-<name>` stays a readable container name, and
# nothing git, podman or a tag would read as anything but a word.
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
# The branch promote makes: a Conventional Commit type and a slug, the shape
# every seat already branches as (`feat/a123-dark-mode`).
TYPES = ("feat", "fix", "perf", "refactor", "docs", "test", "chore", "build", "ci", "style")
TARGET = re.compile(rf"(?:{'|'.join(TYPES)})/[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?")
REPO_NAME = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*")
ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
PORT = re.compile(
    r"(?:(?P<addr>\[[^\]]*\]|[^:]+):)?(?P<host>\d+):(?P<ctr>\d+)(?P<proto>/(?:tcp|udp))?"
)
PORT_MAX = 65535


class ConfigError(ValueError):
    """Anything malformed, a type included: the caller's 2, as every config error is."""


def word(value: object, where: str) -> str:
    """`value` as one plan word, or a ValueError."""
    if not isinstance(value, str | int) or isinstance(value, bool):
        raise ConfigError(f"{where} must be a string, not {type(value).__name__}")
    text = str(value)
    if any(c in text for c in FORBIDDEN):
        raise ConfigError(f"{where} contains a tab, a newline or a control separator")
    return text


def port_number(text: str, where: str) -> int:
    number = int(text)
    if not 1 <= number <= PORT_MAX:
        raise ConfigError(f"{where}: {number} is not a port from 1 to {PORT_MAX}")
    return number


def publish(value: object) -> tuple[str, int]:
    """One `ports` entry as (`-p` value, host port), always on loopback.

    A bare port publishes itself: 8080 is "8080:8080". Everything else is read
    by one pattern, so there is one place an address can get in.
    """
    where = f"[tool.sdlc.vibe] ports entry {value!r}"
    bare = isinstance(value, int) and not isinstance(value, bool)
    text = f"{value}:{value}" if bare else value
    m = PORT.fullmatch(text) if isinstance(text, str) else None
    if m is None:
        raise ConfigError(
            f'{where} must be a port, "HOST:CONTAINER" or "{LOOPBACK}:HOST:CONTAINER"'
        )
    if m["addr"] not in (None, LOOPBACK):
        raise ConfigError(
            f"{where} binds {m['addr']}; a vibe publishes on {LOOPBACK} only, so it is "
            f"reachable from this machine and nowhere else"
        )
    host = port_number(m["host"], where)
    ctr = port_number(m["ctr"], where)
    return f"{LOOPBACK}:{host}:{ctr}{m['proto'] or ''}", host


def in_repo(repo: Path, key: str, value: object) -> str:
    """A repo-relative path that stays in the tree, as a podman word."""
    text = word(value, f"[tool.sdlc.vibe] {key}")
    target = (repo / text).resolve()
    if Path(text).is_absolute() or not target.is_relative_to(repo.resolve()):
        raise ConfigError(f"[tool.sdlc.vibe] {key} {text!r} is outside the repository")
    rel = str(target.relative_to(repo.resolve())) or "."
    if rel.startswith("-"):
        raise ConfigError(f"[tool.sdlc.vibe] {key} {text!r} begins with '-'")
    return rel


def typed[T](table: dict, key: str, kind: type[T], default: T, what: str) -> T:
    """table[key], or `default`, when it is a `kind`; else a ConfigError."""
    value = table.get(key, default)
    if not isinstance(value, kind):
        raise ConfigError(f"[tool.sdlc.vibe] {key} must be {what}")
    return value


def check_ports(table: dict) -> None:
    ports = typed(table, "ports", list, [], "a list")
    hosts = [publish(p)[1] for p in ports]
    if len(set(hosts)) != len(hosts):
        raise ConfigError("[tool.sdlc.vibe] ports publishes one host port twice")
    if ports and not typed(table, "network", bool, True, "true or false"):
        raise ConfigError("[tool.sdlc.vibe] ports need a network; drop them or network = false")


def check_env(table: dict) -> None:
    for key, value in typed(table, "env", dict, {}, "a table").items():
        if not ENV_KEY.fullmatch(key):
            raise ConfigError(f"[tool.sdlc.vibe] env key {key!r} is not a variable name")
        word(value, f"[tool.sdlc.vibe] env.{key}")


def settings(table: object) -> dict:
    """`[tool.sdlc.vibe]`, checked for shape. Paths are checked at plan time."""
    if table is None:
        return {}
    if not isinstance(table, dict):
        raise ConfigError("[tool.sdlc.vibe] must be a table")
    stray = sorted(set(table) - set(KEYS))
    if stray:
        raise ConfigError(
            f"[tool.sdlc.vibe] has {', '.join(stray)}; the only keys are {', '.join(KEYS)}. "
            f"A vibe takes parameters, never podman options"
        )
    check_ports(table)
    typed(table, "network", bool, True, "true or false")
    check_env(table)
    for i, arg in enumerate(typed(table, "args", list, [], "a list")):
        word(arg, f"[tool.sdlc.vibe] args[{i}]")
    for key in ("containerfile", "context"):
        if key in table:
            word(table[key], f"[tool.sdlc.vibe] {key}")
    return table


def names(project: str, name: str) -> dict[str, str]:
    if not NAME.fullmatch(name):
        raise ConfigError(
            f"vibe name {name!r} must be lowercase letters, digits and inner hyphens, "
            f"at most 40, as: sdlc vibe start dark-mode"
        )
    repo = project.lower()
    if not REPO_NAME.fullmatch(repo):
        raise ConfigError(f"the repository's name {project!r} cannot name a local image")
    return {
        "branch": f"vibe/{name}",
        "image": f"localhost/{repo}:vibe-{name}",
        "container": f"{repo}-vibe-{name}",
    }


def containerfile(repo: Path, table: dict) -> str:
    """The one `[tool.sdlc.vibe]` names, else Containerfile, then Dockerfile."""
    named = "containerfile" in table
    candidates = [in_repo(repo, "containerfile", table["containerfile"])] if named else []
    found = [c for c in candidates or ["Containerfile", "Dockerfile"] if (repo / c).is_file()]
    if not found:
        raise ConfigError(
            f"[tool.sdlc.vibe] containerfile {candidates[0]!r} does not exist"
            if named
            else "there is no Containerfile or Dockerfile at the repo root to build a vibe "
            "from; name one with containerfile in [tool.sdlc.vibe]"
        )
    return found[0]


def runnable(repo: Path, table: dict, n: dict[str, str], name: str) -> list[tuple[str, str]]:
    """The build, the run and where to reach it: what start and up print."""
    context = in_repo(repo, "context", table.get("context", "."))
    if not (repo / context).is_dir():
        raise ConfigError(f"[tool.sdlc.vibe] context {context!r} is not a directory")
    build = ["podman", "build", "-f", containerfile(repo, table), "-t", n["image"], context]
    run = ["podman", "create", "--name", n["container"], "--label", f"sdlc.vibe={name}"]
    if not table.get("network", True):
        run += ["--network", "none"]
    reach = []
    for entry in table.get("ports", []):
        value, host = publish(entry)
        run += ["-p", value]
        reach.append(f"http://{LOOPBACK}:{host}/")
    for key, value in table.get("env", {}).items():
        run += ["-e", f"{key}={word(value, f'env.{key}')}"]
    # `--` before the image: nothing after it is a podman option, and bin/sdlc
    # checks the word that follows it.
    run += ["--", n["image"], *(word(a, "args") for a in table.get("args", []))]
    return [
        ("build", UNIT_SEPARATOR.join(build)),
        ("run", UNIT_SEPARATOR.join(run)),
        *(("reach", r) for r in reach),
    ]


def plan(
    argv: list[str], project: str, repo: Path, table: Callable[[], object]
) -> list[tuple[str, str]]:
    """The plan lines for `sdlc vibe <argv>`. `table` is read only by start and up,
    so a broken config never stands between anyone and `discard`."""
    if not argv or argv[0] not in ACTIONS:
        raise ConfigError(f"sdlc vibe needs one of {', '.join(ACTIONS)}")
    action, rest = argv[0], argv[1:]
    want = 2 if action == "promote" else 1
    if len(rest) != want:
        usage = "<name> <type>/<slug>" if action == "promote" else "<name>"
        raise ConfigError(f"sdlc vibe {action} takes {usage}")
    n = names(project, rest[0])
    lines = list(n.items())
    if action in ("start", "up"):
        lines += runnable(repo, settings(table()), n, rest[0])
    if action == "promote":
        if not TARGET.fullmatch(rest[1]):
            raise ConfigError(
                f"promote names a real branch, <type>/<slug> with a type of "
                f"{', '.join(TYPES)}, as feat/a123-dark-mode; got {rest[1]!r}"
            )
        lines.append(("target", rest[1]))
    return lines


def project_of(repo: Path, env: Mapping[str, str]) -> str:
    """The repo's name, as bin/sdlc's SDLC_PROJECT gives it: the checkout's
    directory, which /repo is not."""
    return env.get("SDLC_PROJECT") or repo.name


def main(argv: Sequence[str]) -> int:
    """`sdlc life vibe <action> ...`: print the plan, in the repo bin/sdlc mounted
    as the working directory. Malformed input is a 2, as every config error is;
    the refusals (a name in use, a vibe/* push) are the host's, which can see them."""
    repo = Path.cwd()
    project = project_of(repo, os.environ)
    try:
        lines = plan(list(argv), project, repo, lambda: tool_sdlc(repo).get("vibe"))
    except ValueError as exc:
        print(f"GATE CANNOT RUN: {exc}", file=sys.stderr)
        return CANNOT_RUN
    for key, value in lines:
        print(f"{key}\t{value}")
    return 0
