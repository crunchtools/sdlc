#!/usr/bin/env python3
"""`sdlc vibe`: the plan sdlc_jobs/life/vibe.py prints, and its wiring in the `sdlc` script.

bin/sdlc runs exactly what the plan says, so the rules pinned here are the safety
of a developer's machine: ports only on 127.0.0.1, no podman options from a repo's
config, names that are one word, and a discard that never reads config.

Run: tests/test_vibe.py   (needs python3 only)
"""

from __future__ import annotations

import atexit
import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

import sdlc_root

from sdlc_jobs.life import vibe

ROOT = sdlc_root.ROOT
SDLC = ROOT / "sdlc"
US = "\x1f"
CANNOT_RUN = 2
FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def refuses(name: str, fn: Callable[[], object], *words: str) -> str:
    """`fn` must raise ValueError whose message holds every word."""
    try:
        fn()
    except ValueError as exc:
        check(name, all(w in str(exc) for w in words), str(exc))
        return str(exc)
    except Exception as exc:
        check(name, False, f"{type(exc).__name__}: {exc}")
        return ""
    check(name, False, "no ValueError")
    return ""


def repo_with(files: dict[str, str] | None = None) -> Path:
    d = Path(tempfile.mkdtemp(prefix="vibe-")).resolve()
    atexit.register(shutil.rmtree, d, True)
    for rel, text in (files if files is not None else {"Containerfile": "FROM scratch\n"}).items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text(text)
    return d


def raising() -> object:
    raise AssertionError("the config must not be read")


def plan(argv: list[str], table: object = None, repo: Path | None = None, project="Demo"):
    return vibe.plan(argv, project, repo or repo_with(), lambda: table)


def ports_of(lines: list[tuple[str, str]]) -> list[str]:
    run = dict(lines)["run"].split(US)
    return [run[i + 1] for i, w in enumerate(run) if w == "-p"]


def ports(entries: list) -> list[str]:
    return ports_of(plan(["start", "x"], {"ports": entries}))


# --- the start/up plan ---
for action in ("start", "up"):
    repo = repo_with()
    table = {"ports": [8080, "9000:80"], "env": {"A": "b"}, "args": ["serve", "--fast"]}
    lines = plan([action, "dark-mode"], table, repo, "Demo")
    d = dict(lines)
    check(
        f"{action}: names",
        d["branch"] == "vibe/dark-mode"
        and d["image"] == "localhost/demo:vibe-dark-mode"
        and d["container"] == "demo-vibe-dark-mode",
        str(lines[:3]),
    )
    check(
        f"{action}: build argv",
        d["build"].split(US)
        == ["podman", "build", "-f", "Containerfile", "-t", "localhost/demo:vibe-dark-mode", "."],
        d["build"],
    )
    run = d["run"].split(US)
    # Created, not run: bin/sdlc reads the network back before it starts it.
    check(
        f"{action}: run head",
        run[:6]
        == ["podman", "create", "--name", "demo-vibe-dark-mode", "--label", "sdlc.vibe=dark-mode"],
        str(run),
    )
    check(f"{action}: the machine's default network, never named", "--network" not in run, str(run))
    i = run.index("--")
    check(
        f"{action}: `--` right before the image, args after",
        run[i + 1] == "localhost/demo:vibe-dark-mode"
        and run[i + 2 :] == ["serve", "--fast"]
        and run.count("--") == 1,
        str(run),
    )
    check(
        f"{action}: ports and env before `--`",
        ports_of(lines) == ["127.0.0.1:8080:8080", "127.0.0.1:9000:80"]
        and "-e" in run[:i]
        and "A=b" in run[:i],
        str(run),
    )
    check(
        f"{action}: one reach line per port",
        [v for k, v in lines if k == "reach"]
        == ["http://127.0.0.1:8080/", "http://127.0.0.1:9000/"],
        str(lines),
    )

check("no ports: no reach line", not [k for k, _ in plan(["start", "x"]) if k == "reach"])

# --- Containerfile, Dockerfile, context ---
check(
    "Containerfile is the default",
    dict(plan(["start", "x"], None, repo_with({"Containerfile": "", "Dockerfile": ""})))[
        "build"
    ].split(US)[3]
    == "Containerfile",
)
check(
    "Dockerfile fallback",
    dict(plan(["start", "x"], None, repo_with({"Dockerfile": ""})))["build"].split(US)[3]
    == "Dockerfile",
)
refuses(
    "no Containerfile -> ValueError",
    lambda: plan(["start", "x"], None, repo_with({})),
    "Containerfile",
)
check(
    "named containerfile and context",
    dict(
        plan(
            ["start", "x"], {"containerfile": "sub/Cf", "context": "sub"}, repo_with({"sub/Cf": ""})
        )
    )["build"].split(US)[3:]
    == ["sub/Cf", "-t", "localhost/demo:vibe-x", "sub"],
)
refuses(
    "containerfile outside the repo",
    lambda: plan(["start", "x"], {"containerfile": "../Containerfile"}),
    "outside",
)
refuses(
    "absolute containerfile",
    lambda: plan(["start", "x"], {"containerfile": "/etc/passwd"}),
    "outside",
)
refuses("context outside the repo", lambda: plan(["start", "x"], {"context": ".."}), "outside")
refuses(
    "containerfile starting with '-'",
    lambda: plan(["start", "x"], {"containerfile": "-f"}, repo_with({"-f": ""})),
    "'-'",
)
DASHED = repo_with({"Containerfile": "", "-c/x": ""})
refuses("context starting with '-'", lambda: plan(["start", "x"], {"context": "-c"}, DASHED), "'-'")
refuses(
    "containerfile that does not exist",
    lambda: plan(["start", "x"], {"containerfile": "Nope"}),
    "does not exist",
)
refuses(
    "context that is not a directory",
    lambda: plan(["start", "x"], {"context": "Containerfile"}),
    "not a directory",
)

# --- ports ---
check("int port", ports([8080]) == ["127.0.0.1:8080:8080"])
check("HOST:CONTAINER", ports(["9000:80"]) == ["127.0.0.1:9000:80"])
check("loopback with /udp kept", ports(["127.0.0.1:9000:80/udp"]) == ["127.0.0.1:9000:80/udp"])
check("/tcp kept", ports(["9000:80/tcp"]) == ["127.0.0.1:9000:80/tcp"])
for bad in ("0.0.0.0:8080:80", "[::]:8080:80", "192.168.1.5:1:2"):
    refuses(f"port {bad} refused, 127.0.0.1 only", lambda b=bad: ports([b]), "127.0.0.1", "only")
refuses("port 0", lambda: ports([0]), "port")
refuses("port 70000", lambda: ports([70000]), "port")
refuses("container port 0", lambda: ports(["80:0"]), "port")
refuses("same host port twice", lambda: ports([8080, "8080:90"]), "twice")
refuses("bool port", lambda: ports([True]), "ports entry")
refuses("garbage port string", lambda: ports(["web"]), "ports entry")
mixed = ports([80, "81:1", "127.0.0.1:82:2/udp", "83:3/tcp"])
check(
    "every -p value starts with 127.0.0.1:",
    bool(mixed) and all(p.startswith("127.0.0.1:") for p in mixed),
    str(mixed),
)

# --- settings ---
for key in ("run", "volumes"):
    refuses(
        f"unknown key {key}",
        lambda key=key: vibe.settings({key: "host"}),
        key,
        "ports, env, args, network, containerfile, context",
    )
refuses("network that is not a bool", lambda: vibe.settings({"network": "host"}), "true or false")
refuses(
    "ports with network = false",
    lambda: vibe.settings({"ports": [80], "network": False}),
    "need a network",
)
offline = dict(vibe.plan(["start", "x"], "demo", repo_with(), lambda: {"network": False}))["run"]
check(
    "network = false runs with --network none",
    offline.split(US)[6:8] == ["--network", "none"] and "-p" not in offline.split(US),
    offline,
)
check("settings(None) is {}", vibe.settings(None) == {})
refuses("settings of a non-table", lambda: vibe.settings(["ports"]), "table")
refuses("env key 1BAD", lambda: vibe.settings({"env": {"1BAD": "x"}}), "1BAD")
for ch, label in (("\t", "tab"), ("\n", "newline"), (US, "unit separator")):
    refuses(f"env value with {label}", lambda ch=ch: vibe.settings({"env": {"A": f"a{ch}b"}}))
    refuses(f"arg with {label}", lambda ch=ch: vibe.settings({"args": [f"a{ch}b"]}))
refuses("non-list args", lambda: vibe.settings({"args": "serve"}), "args")
refuses("non-list ports", lambda: vibe.settings({"ports": 8080}), "ports")
refuses("non-table env", lambda: vibe.settings({"env": ["A=b"]}), "env")

# --- names ---
n = vibe.names("Demo", "a1-b2")
check(
    "valid name",
    n
    == {
        "branch": "vibe/a1-b2",
        "image": "localhost/demo:vibe-a1-b2",
        "container": "demo-vibe-a1-b2",
    },
    str(n),
)
check(
    "valid 1-char and 40-char names", bool(vibe.names("d", "a")) and bool(vibe.names("d", "a" * 40))
)
for bad in ("Bad", "-x", "x-", "a" * 41, "a/b", ""):
    refuses(f"invalid name {bad[:12]!r}", lambda bad=bad: vibe.names("demo", bad))
refuses("repo name that cannot be an image path", lambda: vibe.names("my repo", "x"), "my repo")

# --- promote, discard, actions ---
check(
    "promote target line",
    plan(["promote", "x", "feat/a123-dark-mode"])[-1] == ("target", "feat/a123-dark-mode"),
)
for bad in ("vibe/x", "main", "feat/", "feature/x", "feat/X"):
    refuses(f"promote target {bad!r}", lambda bad=bad: plan(["promote", "x", bad]))
for argv in (
    ["promote"],
    ["promote", "x"],
    ["promote", "x", "feat/a", "y"],
    ["discard"],
    ["discard", "x", "y"],
    ["start"],
    ["start", "x", "y"],
    ["up"],
):
    refuses(f"wrong arg count {argv}", lambda argv=argv: plan(argv), "takes")
refuses("unknown action", lambda: plan(["frobnicate", "x"]), "needs one of")
refuses("no action", lambda: plan([]), "needs one of")

for argv in (["discard", "x"], ["promote", "x", "feat/a"]):
    try:
        out = vibe.plan(argv, "Demo", repo_with({}), raising)
        check(
            f"{argv[0]} never calls the config",
            [k for k, _ in out][:3] == ["branch", "image", "container"],
        )
    except AssertionError:
        check(f"{argv[0]} never calls the config", False, "config callable was called")
check(
    "discard prints no build or run",
    [k for k, _ in vibe.plan(["discard", "x"], "Demo", repo_with({}), raising)]
    == ["branch", "image", "container"],
)

# --- main prints key TAB value and returns 0 ---
# As `sdlc life vibe` runs it: in the mounted repo, its config read from there.
buf = io.StringIO()
main_repo = repo_with(
    {"Containerfile": "FROM scratch\n", "sdlc.toml": "[tool.sdlc.vibe]\nports = [80]\n"}
)
with contextlib.chdir(main_repo), contextlib.redirect_stdout(buf):
    rc = vibe.main(["start", "x"])
rows = [ln.split("\t", 1) for ln in buf.getvalue().splitlines()]
check("main returns 0", rc == 0)
check(
    "main prints key TAB value lines",
    [r[0] for r in rows] == ["branch", "image", "container", "build", "run", "reach"]
    and all(value and "\t" not in value for _, value in rows),
    buf.getvalue(),
)

# --- end to end through the `sdlc` script ---


def sdlc(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(repo),
        "SDLC_REPO": str(repo),
        "SDLC_PROJECT": "demo",
    }
    return subprocess.run(
        [sys.executable, str(SDLC), *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def project(ports_toml: str, extra: str = "") -> Path:
    return repo_with(
        {
            "Containerfile": "FROM scratch\n",
            "pyproject.toml": f'[project]\nname = "demo"\nversion = "0.1.0"\n\n'
            f"[tool.sdlc.vibe]\nports = {ports_toml}\n{extra}",
        }
    )


good = sdlc(project("[8080]"), "life", "vibe", "start", "demo")
check("e2e: start exits 0", good.returncode == 0, good.stderr[-300:])
check(
    "e2e: start prints a run line",
    any(ln.startswith("run\t") for ln in good.stdout.splitlines())
    and "127.0.0.1:8080:8080" in good.stdout,
    good.stdout,
)

broken = project('["0.0.0.0:1:2"]')
bad = sdlc(broken, "life", "vibe", "start", "demo")
check("e2e: non-loopback port exits 2", bad.returncode == CANNOT_RUN, str(bad.returncode))
check("e2e: stderr says 127.0.0.1", "127.0.0.1" in bad.stderr, bad.stderr[-300:])
disc = sdlc(broken, "life", "vibe", "discard", "demo")
check("e2e: discard ignores a broken config", disc.returncode == 0, disc.stderr[-300:])
check("e2e: discard prints the names", disc.stdout.startswith("branch\tvibe/demo\n"), disc.stdout)
stray = sdlc(project("[8080]", 'volumes = ["/:/host"]\n'), "plan", "commit")
check(
    "e2e: stray vibe key fails any command (plan commit)",
    stray.returncode == CANNOT_RUN,
    f"{stray.returncode} {stray.stderr[-300:]}",
)
check("e2e: stray key error names the keys", "ports" in stray.stderr, stray.stderr[-300:])


def main() -> int:
    if FAILED:
        print(f"\n{len(FAILED)} failed: {', '.join(FAILED)}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
