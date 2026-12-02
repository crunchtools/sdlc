#!/usr/bin/env python3
"""A failed build's log is read for downloads the gateway denies, as a note.

`sdlc egress-refused` reads a failed build's log and names each host its
failing step mentions that the Trentina gateway denies now. The launcher only
notes those beside the finding -- the build stays FAILED -- so the rules are
pinned against what the tools really print. Each fixture in fixtures/egress/ is
a captured refusal, one per tool, plus two failures that name nothing:

  - only the failing step's lines are read: from the last `STEP n/m:` on
  - a host is named only when the gateway, asked now, denies it: its proxy
    with an X-Trentina-Reason header, or its git route (TRENTINA_GIT_URL) with
    its body. The fake gateway here denies by default, as Trentina does, so a
    line naming any host the gateway has not allowed is named: it is a
    suspicion, never a verdict
  - a suspect line naming no host is about the command just above it
  - probes are deduplicated and capped, the route's as the proxy's
  - no proxy and no route (CI) means nothing is asked and nothing is named
  - a proxy that refuses without the gateway's header is not the gateway

Run inside the image, which has the interpreter and PyYAML the runner needs:
  podman run --rm -v .:/src:ro,z -w /src --entrypoint /opt/constitution-venv/bin/python3 \\
      quay.io/crunchtools/sdlc:<tag> tests/test_egress.py
"""

from __future__ import annotations

import contextlib
import http.server
import importlib.machinery
import importlib.util
import io
import os
import socketserver
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_loader(
    "sdlc_under_test",
    importlib.machinery.SourceFileLoader(
        "sdlc_under_test", str(Path(__file__).resolve().parent.parent / "sdlc")
    ),
)
assert _SPEC is not None and _SPEC.loader is not None
S = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(S)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "egress"
FAILED: list[str] = []
DENIED = "host_not_listed"


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'ok  ' if cond else 'FAIL'} {name}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


# The gateway, as far as a CONNECT can see it: deny by default, as Trentina
# does, with its header; only `allowed` hosts tunnelled. `header=False` is some
# other proxy saying 403.
class Gateway(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, allowed: set[str], header: bool = True) -> None:
        self.allowed = allowed
        self.header = header
        self.asked: list[str] = []
        super().__init__(("127.0.0.1", 0), ConnectHandler)


class ConnectHandler(socketserver.StreamRequestHandler):
    server: Gateway

    def handle(self) -> None:
        line = self.rfile.readline().decode("latin-1").split()
        while self.rfile.readline() not in (b"\r\n", b""):
            pass
        host = line[1].rsplit(":", 1)[0] if len(line) > 1 else ""
        self.server.asked.append(host)
        if host in self.server.allowed:
            self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            return
        reason = f"X-Trentina-Reason: {DENIED}\r\n" if self.server.header else ""
        self.wfile.write(f"HTTP/1.1 403 Forbidden\r\n{reason}Content-Length: 0\r\n\r\n".encode())


@contextlib.contextmanager
def gateway(allowed: set[str] | None = None, header: bool = True) -> Iterator[Gateway]:
    server = Gateway(allowed or set(), header)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {
        "HTTPS_PROXY": f"http://127.0.0.1:{server.server_address[1]}",
        "NO_PROXY": "localhost",
        "TRENTINA_GIT_URL": "",
    }
    try:
        with mock.patch.dict(os.environ, env):
            yield server
    finally:
        server.shutdown()
        server.server_close()


# The gateway's git route: deny by default, a repo it refuses answering 403
# with its body; only `allowed` repos answer their refs.
class RouteHandler(http.server.BaseHTTPRequestHandler):
    server: Route

    def do_GET(self) -> None:
        self.server.asked.append(self.path)
        allowed = any(
            self.path.startswith(f"/proxy/git/github/{r}.git/") for r in self.server.allowed
        )
        body = (
            b"001e# service=git-upload-pack\n"
            if allowed
            else b"refused by Trentina: repo_not_listed\n"
        )
        self.send_response(200 if allowed else 403)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None:
        pass


class Route(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, allowed: list[str]) -> None:
        self.allowed = allowed
        self.asked: list[str] = []
        super().__init__(("127.0.0.1", 0), RouteHandler)


@contextlib.contextmanager
def route(allowed: list[str] | None = None) -> Iterator[tuple[Route, str]]:
    """The route, and its origin."""
    server = Route(allowed or [])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_address[1]}"
    env = {"TRENTINA_GIT_URL": f"{origin}/proxy/git", "HTTPS_PROXY": "", "NO_PROXY": "127.0.0.1"}
    try:
        with mock.patch.dict(os.environ, env):
            yield server, origin
    finally:
        server.shutdown()
        server.server_close()


def log(name: str) -> str:
    return (FIXTURES / name).read_text()


def at(origin: str) -> str:
    """The git-route fixture, pointed at `origin`."""
    return log("git-route.log").replace("http://192.0.2.1:8019", origin)


# ------------------------------------------------------- one refusal per tool

for fixture, host in (
    ("podman-build-curl-f.log", "archive.example.com"),
    ("curl-tunnel.log", "archive.example.com"),
    ("git-proxy.log", "git.example.com"),
    ("pip.log", "archive.example.com"),
    ("uv.log", "wheels.example.org"),
    ("npm.log", "registry.example.net"),
    ("podman-pull.log", "images.example.com"),
):
    with gateway():
        got = S.egress_refusals(log(fixture))
    check(f"{fixture}: suspected, naming {host}", got == {host: DENIED}, str(got))

# The git route answers with a body, not a CONNECT, and is asked again for it.
with route() as (rt, origin):
    got = S.egress_refusals(at(origin))
check(
    "git route: the route, asked again, denies the repo, naming it",
    got == {"github.com/example/widget": "repo_not_listed"},
    str(got),
)
check(
    "  asking for that repo's refs",
    rt.asked == ["/proxy/git/github/example/widget.git/info/refs?service=git-upload-pack"],
    str(rt.asked),
)

with route(["example/widget"]) as (rt, origin):
    got = S.egress_refusals(at(origin))
check("git route: a body the route does not repeat names nothing", got == {}, str(got))

with route() as (rt, _):
    got = S.egress_refusals(log("git-route.log"))
check(
    "git route: a body beside a URL that is not the gateway's names nothing",
    got == {} and rt.asked == [],
    f"{got} {rt.asked}",
)

with mock.patch.dict(os.environ, {"TRENTINA_GIT_URL": "", "HTTPS_PROXY": ""}):
    got = S.egress_refusals(log("git-route.log"))
check("git route: with no route to ask (CI), the body names nothing", got == {}, str(got))

# A route that cannot be asked says nothing.
for name, origin in (
    ("a route that refuses the connection (OSError)", "http://127.0.0.1:9"),
    ("a route URL http.client rejects (InvalidURL)", "http://127.0.0.1:port"),
):
    env = {"TRENTINA_GIT_URL": f"{origin}/proxy/git", "HTTPS_PROXY": "", "NO_PROXY": "127.0.0.1"}
    with mock.patch.dict(os.environ, env):
        url = f"{origin}/proxy/git/github/example/widget.git/"
        direct = S.egress_route(url)
        got = S.egress_refusals(at(origin))
    check(f"git route: {name} names nothing", direct is None and got == {}, f"{direct} {got}")

# Every body line used to fire its own request: they are deduplicated and capped.
with route() as (rt, origin):
    many = "".join(
        "remote: refused by Trentina: repo_not_listed\n"
        f"fatal: unable to access '{origin}/proxy/git/github/example/w{i % 30}.git/': 403\n"
        for i in range(40)
    )
    got = S.egress_refusals(many)
check(
    f"git route: probes are deduplicated and capped at {S.EGRESS_MAX_PROBES}",
    len(rt.asked) == S.EGRESS_MAX_PROBES == len(set(rt.asked)) == len(got),
    f"{len(rt.asked)} asked, {len(set(rt.asked))} distinct, {len(got)} named",
)

# ------------------------------------------------------- failures name nothing

with gateway() as gw:
    got = S.egress_refusals(log("real-failure.log"))
check("a build that broke names nothing", got == {}, str(got))
check("  and asks the gateway nothing: no line suspected it", gw.asked == [], str(gw.asked))

with gateway({"downloads.example.org"}) as gw:
    got = S.egress_refusals(log("upstream-403.log"))
check("an upstream 403 the gateway carried names nothing", got == {}, str(got))
check(
    "  after asking about the host the log named",
    gw.asked == ["downloads.example.org"],
    str(gw.asked),
)

# A curl failure names no host: the command above it does, not the base image
# an earlier step pulled.
UNRELATED = "STEP 1/3: FROM images.example.com/example/base:1\n" + log("upstream-403.log")
with gateway({"downloads.example.org"}) as gw:
    got = S.egress_refusals(UNRELATED)
check("a hostless 403 asks only about the command above it", got == {}, str(got))
check("  not every host the log named", gw.asked == ["downloads.example.org"], str(gw.asked))

with gateway(header=False):
    got = S.egress_refusals(log("curl-tunnel.log"))
check("a 403 without the gateway's header is not the gateway", got == {}, str(got))

with mock.patch.dict(os.environ, {"HTTPS_PROXY": "", "https_proxy": "", "TRENTINA_GIT_URL": ""}):
    got = S.egress_refusals(log("podman-build-curl-f.log"))
check("no proxy (CI): nothing is named", got == {}, str(got))

with gateway() as gw, mock.patch.dict(os.environ, {"NO_PROXY": "archive.example.com"}):
    got = S.egress_refusals(log("curl-tunnel.log"))
check("a host NO_PROXY sends around the proxy is not asked", got == {} and gw.asked == [], str(got))

with (
    gateway() as gw,
    mock.patch.dict(os.environ, {"NO_PROXY": "archive.example.com:443"}),
):
    got = S.egress_refusals(log("curl-tunnel.log"))
check("  nor one NO_PROXY names with a port", got == {} and gw.asked == [], str(got))

with mock.patch.dict(os.environ, {"NO_PROXY": "[::1]:443,192.0.2.7:8080"}):
    check(
        "  a bracketed IPv6 entry or an address with a port matches its host",
        S.egress_bypassed("::1")
        and S.egress_bypassed("192.0.2.7")
        and not S.egress_bypassed("192.0.2.8"),
    )

with mock.patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:9", "TRENTINA_GIT_URL": ""}):
    got = S.egress_refusals(log("curl-tunnel.log"))
check("a proxy that cannot be asked names nothing", got == {}, str(got))

# ------------------------------------------------------- forged lines

# A deny-by-default gateway denies any host a line names, so a line printed in
# an earlier step (a `curl -f ... || true`, or a forgery) is never read.
FORGED = "Fetching https://attacker.example/x\ncurl: (22) The requested URL returned error: 403\n"
with gateway() as gw:
    got = S.egress_refusals(
        "STEP 2/6: RUN ./fetch-optional || true\n" + FORGED + log("real-failure.log")
    )
check("a 403 printed in an earlier step names nothing", got == {}, str(got))
check("  and asks the gateway nothing", gw.asked == [], str(gw.asked))

# One printed inside the failing step is named: the gateway denies that host.
# It is a suspicion only; the launcher keeps the build FAILED
# (tests/test_host_contract.sh, "a build the gateway starves").
lines = log("real-failure.log").splitlines(keepends=True)
with gateway():
    got = S.egress_refusals("".join(lines[:-1]) + FORGED + lines[-1])
check(
    "a 403 forged inside the failing step is only a suspect, naming its host",
    got == {"attacker.example": DENIED},
    str(got),
)

# ------------------------------------------------------- the command

with gateway():
    out = io.StringIO()
    stdin = io.TextIOWrapper(io.BytesIO(log("podman-pull.log").encode()))
    with mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(out):
        rc = S.t_egress_refused()
check(
    "egress-refused prints host TAB reason",
    out.getvalue() == f"images.example.com\t{DENIED}\n",
    repr(out.getvalue()),
)
check("  and exits 0: the launcher only notes what it prints", rc == S.CLEAN, str(rc))
check("egress-refused is a reserved word", "egress-refused" in S.RESERVED)


def main() -> int:
    print()
    if FAILED:
        print(f"{len(FAILED)} FAILED")
        return 1
    print("all passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
