"""What every job shares: the exit contract, the tools it drives, its outputs.

The tools -- processes and HTTP -- go through one `Tools` object so the suites
can hand a job a fake one: no test runs podman, cosign or the GitHub API.
"""

from __future__ import annotations

import contextlib
import glob
import json
import os
import queue
import re
import secrets
import socket
import subprocess
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import IO, NoReturn, Protocol, TypedDict, Unpack

# One CannotRunError for both import paths: _github's, which ApiError subclasses,
# so an except or isinstance written against either catches every refusal to run.
from sdlc_jobs._github import OPENER, CannotRunError
from sdlc_jobs._tools import git_env

CLEAN = 0
FOUND = 1
CANNOT_RUN = 2
DEFERRED = 3
PODMAN_CANNOT_CREATE = 125  # podman's own error, before anything in the container ran
TIMED_OUT = 124  # what Tools.run reports for a process it stopped at its timeout

FROM_AS_WORDS = 3  # image, AS, name

# The runner's container socket, as the job container sees it: GitHub mounts it there.
SOCKET = "unix:///var/run/docker.sock"
# bin/sdlc's rule, crunchtools/sdlc#181: on an AppArmor engine no-new-privileges
# stacks the container's profile onto crun's (`containers-default//&crun`), and a
# process cannot signal its own child (EPERM). There every container a job starts
# keeps --cap-drop=all and AppArmor and goes without it; anywhere else it is passed.
NNP = "--security-opt=no-new-privileges"
APPARMOR = ["info", "--format", "{{.Host.Security.AppArmorEnabled}}"]
# The fleet's cosign key, public half: what container-release and sign-digest.sh verify with.
FLEET_PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE5TlIf0f5VMBaCLJGtmh9fL3C/xYM
nHVNg0KnBqqs/x+WThX8zEKaGmiZ2SM5336mPfJKZl68/lXBnoWlU0E9Tg==
-----END PUBLIC KEY-----
"""
# sdlc's own key, public half: what scripts/self.sh signs quay.io/crunchtools/sdlc with,
# never the fleet's. boot/keys/sdlc.pub byte for byte, as bin/sdlc-bootstrap inlines it.
SDLC_PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEIGts5za2uZSNyzQshbiqzKvyj0m0
aZrLhD5a78Iqn3JzcWT/Oqz0QDLHy40QgB9J4tn9Nj5LlTPBxng0j4NL+w==
-----END PUBLIC KEY-----
"""
SDLC_IMAGE = "quay.io/crunchtools/sdlc"


def release_key(image: str) -> tuple[str, str]:
    """(public key, whose) that signs `image`: sdlc's for SDLC_IMAGE, the fleet's for the rest."""
    if image == SDLC_IMAGE:
        return SDLC_PUBLIC_KEY, "sdlc's key"
    return FLEET_PUBLIC_KEY, "the fleet key"


SEMVER = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
# A release dispatch's optional `item`: a work-item id (aN) its PR carries as text.
ITEM = re.compile(r"a[0-9]+")


def parse_includes(text: str) -> list[str] | None:
    """A dispatch's `includes`: work-item ids (aN) split on commas or spaces, deduped in order.

    Plain text the Desk passes and nothing looks up. None when any piece is not aN, so
    nothing but ids can reach the release PR's body; [] for a blank input.
    """
    ids = [piece for piece in re.split(r"[,\s]+", text.strip()) if piece]
    if not all(ITEM.fullmatch(piece) for piece in ids):
        return None
    return list(dict.fromkeys(ids))


DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
BUILD_ARG = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=[^\x00-\x1f]*")
BUILD_VAR = re.compile(
    r"\$(?:\{(?P<braced>\w+)(?::?-(?P<default>[^}]*))?\}|(?P<bare>\w+))", re.ASCII
)


def cannot(msg: str) -> NoReturn:
    raise CannotRunError(msg)


def show(proc: subprocess.CompletedProcess[str]) -> None:
    """Print what a tool said, stdout then stderr, into the job's log.

    A streamed run already wrote to the log and captured nothing: both are None.
    """
    print((proc.stdout or "") + (proc.stderr or ""), end="", flush=True)


def step(msg: str) -> None:
    print(f"\n== {msg}", flush=True)


class RunOptions(TypedDict, total=False):
    """The keyword arguments `Tools.run` takes, for the helpers that pass them on."""

    input: str | None
    env: Mapping[str, str] | None
    cwd: str | None
    stream: bool
    timeout: float | None


@dataclass
class Response:
    status: int
    body: bytes

    def json(self) -> object:
        try:
            return json.loads(self.body or b"null")
        except ValueError as exc:
            cannot(f"the API answered {self.status} with no JSON: {exc}")


class Tools:
    """The real processes and network. Suites pass a fake with the same methods."""

    def run(self, argv: list[str], **kw: Unpack[RunOptions]) -> subprocess.CompletedProcess[str]:
        """argv's verdict. `stream` sends its output straight to the job log instead of
        holding it, for the long runs (gates) whose output nothing parses. A process
        still running at `timeout` seconds is killed and reported as exit TIMED_OUT."""
        env, timeout = kw.get("env"), kw.get("timeout")
        try:
            return subprocess.run(
                argv,
                input=kw.get("input"),
                env=None if env is None else dict(env),
                cwd=kw.get("cwd"),
                capture_output=not kw.get("stream", False),
                text=True,
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            out, err = text_of(exc.stdout), text_of(exc.stderr)
            if err and not err.endswith("\n"):
                err += "\n"
            return subprocess.CompletedProcess(
                argv, TIMED_OUT, out, f"{err}timed out after {timeout}s"
            )
        except OSError as exc:
            cannot(f"could not start {argv[0]}: {exc}")

    def converse(
        self,
        argv: list[str],
        messages: list[dict],
        *,
        timeout: int,
        env: Mapping[str, str] | None = None,
    ) -> tuple[dict[int, dict], str, int | None]:
        """Speak JSON-RPC lines on argv's stdio, then kill it: ({id: reply}, why, exit).

        Each message is written in turn, and one with an `id` waits for its reply;
        `why` is "" when every reply came within `timeout` seconds, else what went
        wrong with the tail of its stderr. Lines that are not JSON are logs, skipped.
        `exit` is the process's own exit code when it ended before it was killed.
        """
        with tempfile.TemporaryFile(mode="w+") as errlog:
            try:
                proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=errlog,
                    text=True,
                    env=None if env is None else dict(env),
                )
            except OSError as exc:
                cannot(f"could not start {argv[0]}: {exc}")
            try:
                replies, why = converse_on(proc, messages, timeout, errlog)
                if why:  # its stdout closed or it went silent: let an exit land
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=2)
                return replies, why, proc.poll()
            finally:
                proc.kill()
                proc.wait()

    def http(
        self, method: str, url: str, headers: Mapping[str, str], payload: bytes | None = None
    ) -> Response:
        if not url.startswith("https://"):
            cannot(f"refusing a non-https URL: {url}")
        req = urllib.request.Request(url, data=payload, method=method, headers=dict(headers))  # noqa: S310
        try:
            with OPENER.open(req, timeout=60) as resp:  # a redirect: _github.SafeRedirect
                return Response(resp.status, resp.read())
        except urllib.error.HTTPError as exc:
            return Response(exc.code, exc.read())
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            cannot(f"{method} {url}: {exc}")


def text_of(output: str | bytes | None) -> str:
    """What a timed-out process had said: TimeoutExpired keeps bytes even under text=True."""
    return output.decode(errors="replace") if isinstance(output, bytes) else output or ""


def converse_on(
    proc: subprocess.Popen[str], messages: list[dict], timeout: int, errlog: IO[str]
) -> tuple[dict[int, dict], str]:
    """`Tools.converse` on a started process; readline() blocks, so a thread reads."""
    stdin, stdout = proc.stdin, proc.stdout
    if stdin is None or stdout is None:
        cannot("the process was started without stdio pipes")
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        for line in stdout:
            lines.put(line)
        lines.put(None)

    def tail() -> str:
        errlog.seek(0)
        return errlog.read()[-4000:]

    threading.Thread(target=pump, daemon=True).start()
    deadline = time.monotonic() + timeout
    replies: dict[int, dict] = {}
    for msg in messages:
        try:
            stdin.write(json.dumps(msg) + "\n")
            stdin.flush()
        except BrokenPipeError:
            return replies, f"the server exited before {msg['method']}:\n{tail()}"
        if "id" in msg and (why := await_reply(lines, msg, replies, deadline, timeout)):
            return replies, f"{why}:\n{tail()}"
    return replies, ""


def await_reply(
    lines: queue.Queue[str | None],
    msg: dict,
    replies: dict[int, dict],
    deadline: float,
    timeout: int,
) -> str:
    """Read lines into `replies` until `msg`'s id is answered: '' then, else why not."""
    while msg["id"] not in replies:
        try:
            line = lines.get(timeout=max(deadline - time.monotonic(), 0.1))
        except queue.Empty:
            return f"no reply to {msg['method']} within {timeout}s"
        if line is None:
            return f"the server exited without answering {msg['method']}"
        reply = json_line(line)  # a log line on stdout is skipped
        if isinstance(reply, dict) and isinstance(reply.get("id"), int):
            replies[reply["id"]] = reply
    return ""


def json_line(line: str) -> object:
    try:
        return json.loads(line)
    except ValueError:
        return None


def must(tools: Tools, argv: list[str], **kw: Unpack[RunOptions]) -> str:
    """Run argv; its stdout, or exit 2 naming what failed. For steps that are not gates."""
    proc = tools.run(argv, **kw)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-5:]
        cannot(f"`{' '.join(argv[:3])}` exited {proc.returncode}: {' / '.join(tail)}")
    return proc.stdout


def call(
    tools: Tools, env: Mapping[str, str], method: str, path: str, body: object = None
) -> Response:
    """One GitHub REST call with the job's own GITHUB_TOKEN, whatever it answers."""
    base = env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    if not base.startswith("https://"):
        cannot(f"GITHUB_API_URL is not https: {base}")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "sdlc-event",
    }
    if env.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {env['GITHUB_TOKEN']}"
    payload = None
    if body is not None:
        payload = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    return tools.http(method, base + path, headers, payload)


def api(
    tools: Tools, env: Mapping[str, str], method: str, path: str, body: object = None
) -> object:
    """`call`, where anything but 200, 201 or 204 is a 2. Use `call` to read a 404."""
    resp = call(tools, env, method, path, body)
    if resp.status not in (200, 201, 204):
        cannot(f"{method} {path} answered {resp.status}: {resp.body[:300]!r}")
    return resp.json()


def set_output(env: Mapping[str, str], name: str, value: str) -> None:
    """Append one step output to $GITHUB_OUTPUT, multi-line safe."""
    path = env.get("GITHUB_OUTPUT")
    if not path:
        cannot("GITHUB_OUTPUT is not set: this job's result would be lost")
    delim = f"EOF_{secrets.token_hex(16)}"
    if delim in value:
        cannot("output collides with its delimiter")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"{name}<<{delim}\n{value}\n{delim}\n")


def needed(name: str, result: str | None) -> None:
    """A job the plan needed must have succeeded; skipped is a failure, not a pass."""
    if result != "success":
        cannot(f"`{name}` was needed and its result is {result or 'missing'!r}, not success")


def workspace(env: Mapping[str, str]) -> Path:
    return Path(env.get("GITHUB_WORKSPACE") or os.getcwd())


def fetch_tree(tools: Tools, env: Mapping[str, str], root: Path, repo: str) -> None:
    """The one commit this event names, into an empty workspace: no actions/checkout.

    The fleet file has no checkout step, so every job that reads the tree
    (check, image, pypi) fetches it here first.

    Depth 1, authenticated with the job's token by a per-command extraheader, so
    no credential is written to .git/config. A workspace that is already a git
    tree (a laptop, a test) is left as it is.
    """
    if (root / ".git").exists():
        return
    sha = env.get("GITHUB_SHA", "")
    if not sha or not repo:
        cannot("GITHUB_SHA and GITHUB_REPOSITORY name the commit to check; one is unset")
    server = env.get("GITHUB_SERVER_URL") or "https://github.com"
    token = env.get("GITHUB_TOKEN", "")
    root.mkdir(parents=True, exist_ok=True)
    genv = {**env, **git_env(root, token, env)}
    for argv in (
        ["git", "init", "-q", "."],
        ["git", "remote", "add", "origin", f"{server}/{repo}"],
        ["git", "fetch", "-q", "--depth=1", "origin", sha],
        ["git", "checkout", "-q", "FETCH_HEAD"],
    ):
        must(tools, argv, cwd=str(root), env=genv)


def release_tags(tools: Tools, env: Mapping[str, str], root: Path) -> set[str]:
    """The versions origin has a release tag (vX.Y.Z) for, without the `v`."""
    genv = {**env, **git_env(root, env.get("GITHUB_TOKEN", ""), env)}
    out = must(
        tools, ["git", "ls-remote", "--tags", "origin", "refs/tags/v*"], cwd=str(root), env=genv
    )
    names = (line.partition("\t")[2].removeprefix("refs/tags/v") for line in out.splitlines())
    return {n.removesuffix("^{}") for n in names if SEMVER.fullmatch(n.removesuffix("^{}"))}


def release_tags_here(
    tools: Tools, env: Mapping[str, str], root: Path, token: str = ""
) -> list[str]:
    """The X.Y.Z of each release tag (vX.Y.Z) naming GITHUB_SHA, newest first.

    `token`, else env's GITHUB_TOKEN, reaches git only as git_auth's extraheader,
    so a caller whose env drops the token can still list a private repo's tags.
    """
    sha = env.get("GITHUB_SHA", "")
    genv = {**env, **git_env(root, token or env.get("GITHUB_TOKEN", ""), env)}
    out = must(
        tools, ["git", "ls-remote", "--tags", "origin", "refs/tags/v*"], cwd=str(root), env=genv
    )
    found: set[str] = set()
    for line in out.splitlines():
        commit, _, ref = line.partition("\t")
        name = ref.removeprefix("refs/tags/").removesuffix("^{}").removeprefix("v")
        if commit == sha and SEMVER.fullmatch(name):
            found.add(name)
    return sorted(found, key=lambda v: tuple(map(int, v.split("."))), reverse=True)


def tool_sdlc(root: Path) -> dict:
    """The repo's [tool.sdlc]: pyproject.toml, or sdlc.toml without one; {} for neither."""
    # sdlc.toml holds the same [tool.sdlc] tables as pyproject.toml, as `sdlc` reads it.
    for name in ("pyproject.toml", "sdlc.toml"):
        path = root / name
        if not path.is_file():
            continue
        try:
            doc: object = tomllib.loads(path.read_text())
        except (OSError, tomllib.TOMLDecodeError) as exc:
            cannot(f"{name} does not parse: {exc}")
        for k in ("tool", "sdlc"):
            doc = doc.get(k, {}) if isinstance(doc, dict) else {}
        if not isinstance(doc, dict):
            cannot(f"[tool.sdlc] in {name} is not a table")
        return doc
    return {}


# A container-release call's inputs, which scripts/convert_repo.py moves into
# [tool.sdlc.image]. The image job enforces the first group (the boot keys through
# sdlc_jobs/_boot.py). The second is repo shell, or the runner's disk, which a job
# that holds the registry secrets and the socket must not run: the `boot` job, which
# holds no secret, runs them against the gated image (sdlc_jobs/boot.py, #118).
IMAGE_ENFORCED = {
    "image",
    "publish",
    "containerfile",
    "context",
    "rhsm",
    "redhat-registry",
    "format",
    "build-args",
    "boot",
    "boot-env",
    "boot-run-args",
    "boot-cmd",
    "boot-units",
    "boot-port",
    "boot-path",
    "boot-timeout",
    "boot-none-reason",
    "pr-build-paths",
    "disk",  # a bootc image's disk, [tool.sdlc.image.disk] (sdlc_jobs/_disk.py)
}
BOOT_JOB = {"boot-command", "contract-test", "free-disk"}


def image_settings(root: Path, repo: str) -> dict:
    """[tool.sdlc.image], checked; `image` is quay.io/crunchtools/<repo>, nothing else.

    The registry credentials are the org's, so a repo that could name any image
    could push over another repo's. `image` may only restate its own.

    A string `image` is the seat's launcher tag (bin/sdlc), not these settings.
    """
    given = tool_sdlc(root).get("image", {})
    s = dict(given) if isinstance(given, dict) else {}
    stray = sorted(set(s) - IMAGE_ENFORCED - BOOT_JOB)
    if stray:
        cannot(f"[tool.sdlc.image] has {', '.join(stray)}, which is no setting of the image job")
    own = f"quay.io/crunchtools/{repo.rpartition('/')[2]}"
    s.setdefault("image", own)
    if s["image"] != own:
        cannot(f"[tool.sdlc.image] image must be this repo's own, {own}; got {s['image']!r}")
    for key in ("rhsm", "redhat-registry"):
        if not isinstance(s.get(key, False), bool):
            cannot(f"[tool.sdlc.image] {key} must be true or false")
    if s.get("format", "docker") not in ("docker", "oci"):
        cannot("[tool.sdlc.image] format must be docker or oci")
    # The build is container-build's plan, so the file and context are named there.
    named = s.get("containerfile", "Containerfile")
    if named not in ("Containerfile", "Dockerfile") or s.get("context", ".") != ".":
        cannot(
            "[tool.sdlc.image] containerfile and context are read from "
            "[tool.sdlc.ci.container-build]; move them there"
        )
    if not isinstance(s.get("publish", True), bool):
        cannot("[tool.sdlc.image] publish must be true or false")
    pr_build_paths(s)
    return s


PR_BUILD_PATHS_MAX = 50


def pr_build_paths(settings: dict) -> list[re.Pattern[str]]:
    """`pr-build-paths`: globs of repo paths a pull request test-builds the image for.

    They add to check.IMAGE_INPUTS (a Containerfile, an ignore file, a lockfile)
    for an image that also copies other files in, such as deps/ or rootfs/.
    Matched against the paths GitHub lists, from the repo root: `**` crosses
    directories, `*` does not. A path that leaves the repo, or is absolute, is a 2.
    """
    given = settings.get("pr-build-paths", [])
    where = "[tool.sdlc.image] pr-build-paths"
    if not isinstance(given, list) or not all(isinstance(g, str) for g in given):
        cannot(f"{where} must be a list of glob patterns")
    if len(given) > PR_BUILD_PATHS_MAX:
        cannot(f"{where} holds {len(given)} patterns; at most {PR_BUILD_PATHS_MAX}")
    for g in given:
        if not g.strip() or g.startswith("/") or "\\" in g or ".." in g.split("/"):
            cannot(f"{where}: {g!r} is not a glob of paths inside the repo")
    return [
        re.compile(glob.translate(g, recursive=True, include_hidden=True, seps="/")) for g in given
    ]


def build_args(settings: dict) -> list[str]:
    """`build-args`, container-release's KEY=VALUE lines; or a 2."""
    given = settings.get("build-args", "")
    if not isinstance(given, str):
        cannot("build-args must be a string of KEY=VALUE lines")
    out = [kv.strip() for kv in given.splitlines() if kv.strip()]
    for kv in out:
        if not BUILD_ARG.fullmatch(kv):
            cannot(f"build-args line {kv.split('=')[0]!r} is not KEY=VALUE")
    return out


def build_arg_map(settings: dict) -> dict[str, str]:
    """build-args as the FROM lines read them: KEY -> VALUE."""
    return dict(kv.split("=", 1) for kv in build_args(settings))


# The images a repo publishes besides quay.io/crunchtools/<repo>, by repo. The
# registry credentials are the org's, so this is the authority on who may push
# where, and it lives HERE, reviewed in sdlc, never in the repo that benefits: a
# repo's own config could otherwise name another repo's image. Not a prefix rule
# either: `foo` claiming every `foo-*` would claim the image of a repo `foo-bar`.
# images-rotv is a legacy name, kept because hosts pull it by that name.
EXTRA_IMAGES: dict[str, tuple[str, ...]] = {
    "crunchtools/rotv": ("rotv-dev", "images-rotv"),
    "crunchtools/trentina": ("trentina-demo", "trentina-l2-model", "trentina-opencv"),
}
# An extra image's entry: where it is built from, plus the image job's own settings.
# `image` and `publish` are the root image's: an entry's name is its image.
IMAGE_ENTRY_KEYS = (IMAGE_ENFORCED | BOOT_JOB | {"name"}) - {
    "image",
    "publish",
    "pr-build-paths",  # the repo's pull requests, not an image's
}
IMAGE_NAME = re.compile(r"[a-z0-9]+(?:[._-][a-z0-9]+)*")


def image_owner(path: str) -> str:
    """The repo whose `promote` signs quay.io/<path> (`crunchtools/<name>`), as `owner/name`."""
    name = path.rpartition("/")[2]
    return next(
        (repo for repo, names in EXTRA_IMAGES.items() if name in names), f"crunchtools/{name}"
    )


@dataclass
class Image:
    """One image a repo publishes: the root Containerfile's, or a `[[tool.sdlc.images]]` entry.

    `containerfile` and `context` are repo-relative; the root image's are None, because
    its build is container-build's plan, which names them.
    """

    name: str
    settings: dict
    containerfile: str | None = None
    context: str | None = None

    @property
    def ref(self) -> str:
        return f"quay.io/crunchtools/{self.name}"

    @property
    def root(self) -> bool:
        return self.containerfile is None


def in_checkout(root: Path, value: object, where: str, *, directory: bool) -> str:
    """A repo-relative path that stays in the checkout after symlinks; or a 2."""
    if not isinstance(value, str) or not value or value.startswith("/") or "\\" in value:
        cannot(f"{where} must be a path relative to the repo root; got {value!r}")
    real = (root / value).resolve()
    if not real.is_relative_to(root.resolve()):
        cannot(f"{where} {value!r} leaves the checkout")
    if not (real.is_dir() if directory else real.is_file()):
        cannot(f"{where} {value!r} is not a {'directory' if directory else 'file'} in the repo")
    return value


def images(root: Path, repo: str) -> list[Image]:
    """Every image this repo publishes, checked: its root image unless `publish = false`,
    then each `[[tool.sdlc.images]]` entry, in the order written.

    An entry's `name` must be one EXTRA_IMAGES gives this repo. Its `containerfile`
    (required) and `context` (default `.`) are read from the entry, and the rest of it
    holds the same settings as `[tool.sdlc.image]`, for that image alone.
    """
    out: list[Image] = []
    settings = image_settings(root, repo)
    name = repo.rpartition("/")[2]
    if settings.get("publish", True) and any(
        (root / f).is_file() for f in ("Containerfile", "Dockerfile")
    ):
        out.append(Image(name, settings))
    given = tool_sdlc(root).get("images", [])
    if not isinstance(given, list) or not all(isinstance(e, dict) for e in given):
        cannot("[tool.sdlc] images must be an array of tables, [[tool.sdlc.images]]")
    for entry in given:
        out.append(image_entry(root, repo, entry, [i.name for i in out]))
    return out


def image_entry(root: Path, repo: str, entry: dict, taken: list[str]) -> Image:
    """One `[[tool.sdlc.images]]` entry, checked; `taken` are the names before it."""
    extra = entry.get("name")
    where = f"[[tool.sdlc.images]] {extra!r}"
    allowed = EXTRA_IMAGES.get(repo, ())
    if not isinstance(extra, str) or not IMAGE_NAME.fullmatch(extra):
        cannot(f"[[tool.sdlc.images]] name must be an image name; got {extra!r}")
    if extra not in allowed:
        own = repo.rpartition("/")[2]
        cannot(
            f"{where}: {repo} may publish only {', '.join([own, *allowed])}; another "
            "image is added to EXTRA_IMAGES in sdlc_jobs/_core.py, reviewed in sdlc"
        )
    if extra in taken:
        cannot(f"{where} is named twice")
    stray = sorted(set(entry) - IMAGE_ENTRY_KEYS)
    if stray:
        cannot(f"{where} has {', '.join(stray)}, which is no setting of an image")
    if "containerfile" not in entry:
        cannot(f"{where} needs containerfile")
    cf = in_checkout(root, entry["containerfile"], f"{where} containerfile", directory=False)
    ctx = in_checkout(root, entry.get("context", "."), f"{where} context", directory=True)
    s = {k: v for k, v in entry.items() if k not in ("name", "containerfile", "context")}
    for key in ("rhsm", "redhat-registry"):
        if not isinstance(s.get(key, False), bool):
            cannot(f"{where} {key} must be true or false")
    if s.get("format", "docker") not in ("docker", "oci"):
        cannot(f"{where} format must be docker or oci")
    return Image(extra, s, cf, ctx)


def plan(env: Mapping[str, str]) -> dict:
    """check's plan as a later job reads it from SDLC_CHECK; {} when absent.

    The plan is a plan, never an authority: it says which jobs are needed, and
    each job re-checks what it acts on. Its shape, written by check.py:

        image    bool  image and promote run (default-branch push of an image
                       repo, the weekly rebuild, a moved parent digest, or a
                       `promote_tag` dispatch)
        boot     bool  boot runs after image: an image sets boot-command,
                       contract-test or free-disk, the boot job's keys
        release  null, or {"version": "X.Y.Z", "publish": "pypi" | "", "pr": N}
                 on the push that merges an App-authored ashigaru/release-X.Y.Z
        write    bool  write runs outside its own events: a release merge, or
                       the weekly audit with an alert to keep
        weekly   bool  this is the weekly run (audit, rebuild, keepalive)
        audit    null, or {"found": bool, "summary": str} on the weekly run
        assets   bool  assets runs after write: a release merge in a repo with
                       [[tool.sdlc.assets]]
        promote_tag  absent, or {"version": "X.Y.Z", "sha": "<the tag's commit>"} on
                 a `promote_tag` dispatch: the commit check gated in place of the
                 head, which image, boot and promote must find the tag still names
        rebuild  absent, or {"version": "X.Y.Z", "sha": "<the tag's commit>"} on a
                 scheduled rebuild whose head no release tag names: the newest
                 release tag's commit, which image and promote build in its place
        poll     absent, or true on a parent poll that found a parent it cannot read
                 without a login: image compares it with its own and, when nothing
                 moved, hands on {"unchanged": true} for boot and promote to skip
        pages    bool  pages runs: a repo with [tool.sdlc.pages], on a
                       default-branch push, a bare dispatch, or a poll that found
                       its products' releases differ from the site's index.json
    """
    raw = env.get("SDLC_CHECK") or "{}"
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        cannot(f"SDLC_CHECK is not JSON: {exc}")
    if not isinstance(doc, dict):
        cannot("SDLC_CHECK is not an object")
    return doc


def podman(env: Mapping[str, str]) -> list[str]:
    """podman driving the runner's engine through the socket, never one of its own."""
    return ["podman", "--remote", "--url", env.get("CONTAINER_HOST") or SOCKET]


class Answer(Protocol):
    """What any job's runner hands back: Tools.run's, _tools.run's, subprocess.run's."""

    @property
    def returncode(self) -> int: ...
    @property
    def stdout(self) -> str: ...


UNASKED = (OSError, subprocess.SubprocessError, CannotRunError)  # an engine that cannot be asked


def no_new_privileges(env: Mapping[str, str], ask: Callable[[list[str]], Answer]) -> list[str]:
    """[NNP], or [] when the engine reports AppArmor; `ask` runs an argv with the job's own
    runner. An engine that does not answer, or cannot be asked, keeps the flag."""
    try:
        proc = ask([*podman(env), *APPARMOR])
    except UNASKED:
        return [NNP]
    apparmor = proc.returncode == 0 and (proc.stdout or "").strip() == "true"
    if apparmor:
        print("the engine enforces AppArmor; containers run without no-new-privileges")
    return [] if apparmor else [NNP]


def host_mount(tools: Tools, env: Mapping[str, str], root: Path) -> tuple[str, str]:
    """(host path of `root`, this container's image), found through the socket.

    A container started through the socket mounts paths on the host, not in this
    container, so the host path comes from inspecting this container (`HOSTNAME`
    is its id) and mapping the longest mount that holds `root`.
    """
    doc = inspect_self(tools, env, str(root))
    host, image = mapped(tools, env, doc, str(root), str(root)), image_of(doc)
    if host is None or not image:
        cannot(f"the workspace {root} is not a mount of this container, or its image is unknown")
    return host, image


def host_of(tools: Tools, env: Mapping[str, str], path: Path) -> str:
    """The host path of any `path` of this container, mapped as `host_mount` maps the workspace."""
    cwd = str(path.parent)
    host = mapped(tools, env, inspect_self(tools, env, cwd), str(path), cwd)
    if host is None:
        cannot(f"{path} is not on a mount of this container, so the engine cannot mount it")
    return host


def mapped(tools: Tools, env: Mapping[str, str], doc: Mapping, where: str, cwd: str) -> str | None:
    """`where` on the host, by the longest mount of the inspected container that holds it."""
    best: tuple[int, str] | None = None
    for mount in mounts_of(tools, env, doc, cwd):
        dest = str(mount.get("Destination", "")).rstrip("/")
        inside = bool(dest) and (where == dest or where.startswith(dest + "/"))
        if inside and (best is None or len(dest) > best[0]):
            best = (len(dest), str(mount["Source"]).rstrip("/") + where[len(dest) :])
    return best[1] if best else None


def mounts_of(tools: Tools, env: Mapping[str, str], doc: Mapping, cwd: str) -> list[dict]:
    """An inspected container's mounts, with those it took by --volumes-from.

    Docker lists the inherited mounts under the container's own `Mounts`; podman
    lists none and names the sources in `HostConfig.VolumesFrom`, so boot's
    sibling of the job container finds the workspace there.
    """
    mounts = [m for m in doc.get("Mounts") or [] if isinstance(m, dict)]
    for src in (doc.get("HostConfig") or {}).get("VolumesFrom") or []:
        name = str(src).split(":", 1)[0]
        try:
            other = json.loads(must(tools, [*podman(env), "inspect", name], cwd=cwd))[0]
        except (ValueError, IndexError, TypeError) as exc:
            cannot(
                f"podman inspect of {name} (this container's --volumes-from) did not parse: {exc}"
            )
        mounts += [m for m in other.get("Mounts") or [] if isinstance(m, dict)]
    return mounts


SELF_ID = re.compile(
    r"containers/([0-9a-f]{64})/(?:userdata/)?(?:hostname|hosts|resolv\.conf) /etc/"
)


def own_container_id(mountinfo: str = "/proc/self/mountinfo") -> str:
    """This container's id, from the engine's mount of /etc/hostname ("" if none).

    A step runs by `docker exec`, which exports no HOSTNAME, and a runner's
    engine may give the job container the runner's hostname; the id the engine
    names the hostname file by is the one it answers `inspect` to.
    """
    try:
        found = SELF_ID.search(Path(mountinfo).read_text(errors="replace"))
    except OSError:
        return ""
    return found.group(1) if found else ""


def inspect_self(tools: Tools, env: Mapping[str, str], cwd: str | None = None) -> dict:
    """`podman inspect` of this container, through the socket, by `own_container_id`."""
    me = own_container_id() or env.get("HOSTNAME") or socket.gethostname()
    if not me:
        cannot("HOSTNAME is not set: cannot find this container through the socket")
    try:
        doc = json.loads(must(tools, [*podman(env), "inspect", me], cwd=cwd))[0]
    except (ValueError, IndexError, TypeError) as exc:
        cannot(f"podman inspect of this container did not parse: {exc}")
    if not isinstance(doc, dict):
        cannot("podman inspect of this container is not an object")
    return doc


def image_of(doc: Mapping[str, object]) -> str:
    """The image an inspected container runs: the name it was run by when that is
    pinned by digest (the bootstrap runs it so), which the launcher needs; else
    the image id, which `podman run` takes as well. "" when neither is known."""
    name = str(doc.get("ImageName") or "")
    if "@sha256:" in name:
        return name
    # podman's Docker API (the runner VMs' `docker run`) records the image's tag,
    # not the digest it was run by; its ImageDigest still says which one it is.
    digest = str(doc.get("ImageDigest") or "")
    repo = name.rsplit(":", 1)[0] if ":" in name.rsplit("/", 1)[-1] else name
    if repo and DIGEST.fullmatch(digest):
        return f"{repo}@{digest}"
    return str(doc.get("Image") or "")


def run_job(job: ModuleType, event_name: str, event: dict, env: Mapping[str, str]) -> int:
    """Run a job module's `main` (ai, write, gate), which makes its own tools, or
    its `run` with the real tools, the one place `Tools` is made.

    Its verdict must be one of the exit codes; anything else, and any exception
    that is not a CannotRunError, is a 2.
    """
    # `main` first: ai.py has a `run` of its own with another signature.
    try:
        if hasattr(job, "main"):
            verdict = job.main(event_name, event, env)
        elif hasattr(job, "run"):
            verdict = job.run(event_name, event, env, Tools())
        else:
            cannot(f"job {job.__name__} has neither run nor main")
    except Exception as exc:
        # A refusal stands; any other exception is a bug in the job, and a bug
        # is never a verdict: not a 1 (FOUND).
        if isinstance(exc, CannotRunError):
            raise
        cannot(f"job {job.__name__} raised {type(exc).__name__}: {exc}")
    if verdict == DEFERRED:
        cannot(f"job {job.__name__} deferred to CI, and a job is CI: nothing was judged")
    if verdict not in (CLEAN, FOUND, CANNOT_RUN):
        cannot(f"job {job.__name__} returned {verdict!r}, outside the exit contract")
    return verdict


def expand_build_vars(image: str, args: Mapping[str, str], *, strict: bool) -> str:
    """`image` with its $VAR and ${VAR:-default} filled in from the Containerfile's ARGs.

    Strict, an unset variable with no default is a 2; otherwise it expands to nothing.
    """

    def value(m: re.Match[str]) -> str:
        name = m["braced"] or m["bare"]
        if strict and name not in args and m["default"] is None:
            cannot(f"FROM {image} uses a build variable with no default: the parent is unknown")
        return args.get(name, m["default"] or "")

    return BUILD_VAR.sub(value, image)


ESCAPE_DIRECTIVE = re.compile(r"#[ \t]*escape[ \t]*=[ \t]*(.).*", re.DOTALL)


def containerfile_text(path: Path) -> str:
    """A Containerfile's text: strict UTF-8, and only what `logical_lines` accepts."""
    try:
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        cannot(f"{path.name} is not readable as UTF-8: {exc}")
    plain_text(text, path.name)
    return text


def plain_text(text: str, where: str = "the Containerfile") -> None:
    """Refuse what buildah and Python would split differently: \\r, any control character
    but \\n and \\t, and any whitespace that is not ASCII. buildah breaks lines on \\n only."""
    for i, ch in enumerate(text):
        if ch not in "\n\t " and (ch.isspace() or not ch.isprintable()):
            line = text.count("\n", 0, i) + 1
            cannot(f"{where} line {line} holds {ch!r}: only space, \\n and \\t are whitespace here")


def escape_of(lines: list[str]) -> str:
    """The escape character the leading parser directives set, as imagebuilder reads them.

    Each leading line, left-trimmed, that is `# escape=` sets it from the first
    character after the `=` (the rest is ignored); a second one, or a character that
    is not `\\` or a backtick, fails the build, so it is a 2 here. Any other line, a
    blank or `# syntax=` too, ends the directives.
    """
    escape, seen = "\\", False
    for line in lines:
        found = ESCAPE_DIRECTIVE.fullmatch(line.lstrip(" \t").lower())
        if not found:
            break
        if seen:
            cannot("the Containerfile has two escape directives, which buildah refuses")
        if found[1] not in ("\\", "`"):
            cannot(f"the Containerfile's escape directive sets {found[1]!r}, which buildah refuses")
        escape, seen = found[1], True
    return escape


def logical_lines(text: str) -> list[str]:
    """A Containerfile's instructions, one string each, as buildah reads them."""
    return [joined for _start, joined in instructions(text)]


def instructions(text: str) -> list[tuple[int, str]]:
    """Each instruction as buildah reads it, with the index of the line it starts on.

    imagebuilder's Parse: lines break on \\n only (`plain_text` refuses anything else
    that could). A line that is a comment once left-trimmed is dropped, and never
    continues. An escape at the end of a line, before any blanks, continues it: the
    escape and those blanks go, and the next line is appended as it stands, leading
    blanks and all, except that a blank or comment line inside is skipped. A RUN,
    COPY or ADD (or an ONBUILD of one) that names a heredoc owns the lines up to its
    terminator; they are no instructions.
    """
    plain_text(text)
    lines = text.split("\n")
    if lines and not lines[-1]:
        lines.pop()
    continued = re.compile(re.escape(escape_of(lines)) + r"[ \t]*$")
    out: list[tuple[int, str]] = []
    i = 0
    while i < len(lines):
        line = lines[i].lstrip(" \t")
        if line.startswith("#"):
            i += 1
            continue
        start = i
        joined, i = instruction(lines, i, continued)
        if joined is not None:
            out.append((start, joined))
            i = past_heredocs(lines, i, heredocs(joined))
    return out


def instruction(lines: list[str], i: int, continued: re.Pattern[str]) -> tuple[str | None, int]:
    """The instruction that starts at line `i`, joined, and the line after it; None for
    a blank line. Blank and comment lines inside it are skipped."""
    line = lines[i].lstrip(" \t")
    i += 1
    parts: list[str] = []
    while True:
        found = continued.search(line)
        parts.append(line[: found.start()] if found else line)
        while found and i < len(lines) and lines[i].lstrip(" \t")[:1] in ("", "#"):
            i += 1
        if not found or i == len(lines):
            break
        line = lines[i]
        i += 1
    joined = "".join(parts)
    return (joined if joined or found else None), i


def past_heredocs(lines: list[str], i: int, docs: list[tuple[str, bool]]) -> int:
    """The line after the bodies of `docs`, which start at line `i`, one after another."""
    for name, chomp in docs:
        while i < len(lines) and (lines[i].lstrip("\t") if chomp else lines[i]) != name:
            i += 1
        if i == len(lines):
            cannot(f"the heredoc {name!r} is never terminated, which buildah refuses")
        i += 1
    return i


HEREDOC_WORD = re.compile(r"(\d*)<<(-?)[ \t]*([^<]*)", re.ASCII)
DOLLAR_NAME = re.compile(r"\d+|[@*#?$!-]|[^\W\d]\w*")


def heredocs(instruction: str) -> list[tuple[str, bool]]:
    """Each heredoc an instruction opens, (terminator, whether leading tabs go), in order.

    buildkit's heredocsFromLine over imagebuilder's node: only a RUN, COPY or ADD, or
    an ONBUILD of one; a word of the line, lexed as its shell lexer does with quotes
    and escapes kept, that is `[n]<<[-]word`. With nothing set,
    `$X` and `${X}` stay as written; `shell_words` refuses a `${...}` it would mangle.
    """
    words = [w.upper() for w in instruction.split()[:2]]
    if words[:1] == ["ONBUILD"]:
        words = words[1:]
    if "<<" not in instruction or not words or words[0] not in HEREDOC_OPS:
        return []
    out: list[tuple[str, bool]] = []
    for word in shell_words(instruction, raw=True) or []:
        found = HEREDOC_WORD.fullmatch(word)
        if not found or not found[3]:
            continue
        names = shell_words(found[3], raw=False) or []  # the line lexed, so this does
        if len(names) == 1:
            out.append((names[0], found[2] == "-"))
    return out


HEREDOC_OPS = ("RUN", "COPY", "ADD")


def shell_words(text: str, *, raw: bool) -> list[str] | None:
    """buildkit's shell lexer's word split, with no variables set; None where it errs.

    `raw` keeps quotes and escapes, as heredocsFromLine lexes a line; otherwise they
    go, as ParseHeredoc reads a terminator. `<<` keeps the blanks after it in its word.
    A `${...}` with a modifier is a 2: the lexer mangles the word it sits in.
    """
    words: list[str] = []
    buf, i = "", 0
    while i < len(text):
        if text[i] in " \t":
            words += [buf] if buf else []
            buf, i = "", i + 1
            continue
        piece, i = shell_piece(text, i, raw=raw)
        if piece is None:
            return None
        buf += piece
    return [*words, buf] if buf else words


def shell_piece(text: str, i: int, *, raw: bool) -> tuple[str | None, int]:
    """The lexer's text for what starts at `i`, and where it ends; None where it errs."""
    ch = text[i]
    if ch == "'":
        end = text.find("'", i + 1)
        quoted = None if end < 0 else text[i : end + 1] if raw else text[i + 1 : end]
        return quoted, end + 1
    if ch == '"':
        return double_quoted(text, i, raw=raw)
    if ch == "$":
        return dollar(text, i)
    if text.startswith("<<", i):
        end = i + 2
        while end < len(text) and text[end] in " \t":
            end += 1
        return text[i:end], end
    if ch == "\\":
        return (text[i : i + 2] if raw else text[i + 1 : i + 2]), i + 2
    return ch, i + 1


def double_quoted(text: str, i: int, *, raw: bool) -> tuple[str | None, int]:
    """The "..." at `i`: a backslash escapes only `"`, `$` and itself, kept when `raw`."""
    out = ['"' if raw else ""]
    i += 1
    while i < len(text) and text[i] != '"':
        if text[i] == "$":
            piece, i = dollar(text, i)
            if piece is None:
                return None, i
            out.append(piece)
            continue
        if text[i] == "\\":
            if i + 1 == len(text):
                return None, i
            if raw:
                out.append("\\")
            if text[i + 1] in '"$\\':
                i += 1
        out.append(text[i])
        i += 1
    if i == len(text):
        return None, i
    out.append('"' if raw else "")
    return "".join(out), i + 1


def dollar(text: str, i: int) -> tuple[str | None, int]:
    """The `$...` at `i` as the lexer leaves it with nothing set, and where it ends.

    `$name` and `${name}` stay as written; None where the lexer errs.
    """
    if text[i + 1 : i + 2] != "{":
        return "$", i + 1
    start = i + 2
    if start == len(text) or text[start] in "{}:":
        return None, start
    found = DOLLAR_NAME.match(text, start)
    end = found.end() if found else start
    if text[end : end + 1] == "}":
        return text[i : end + 1], end + 1
    if text[end : end + 1] and text[end] in ":+-?#%/":
        cannot(f"{text[i : end + 1]}...}} sits in a line buildah reads for heredocs: not modelled")
    return None, end


def final_stage(
    text: str, *, strict: bool, overrides: Mapping[str, str] | None = None
) -> tuple[int, str] | None:
    """(index of the FROM the last stage is built on, its image), None without a FROM.

    Global ARG defaults are filled in, and a `FROM <earlier stage>` is followed back to
    the FROM that names a real image. See `expand_build_vars` for `strict`.
    `overrides` are the build's `--build-arg`s, which beat an ARG's default.
    """
    args: dict[str, str] = {}
    stages: list[tuple[str, str | None]] = []
    for raw in logical_lines(text):
        words = raw.split()
        op = words[0].upper() if words else ""
        if op == "ARG" and not stages:
            args.update(
                {k: v.strip("\"'") for k, eq, v in (w.partition("=") for w in words[1:]) if eq}
            )
        elif op == "FROM":
            if not stages:
                args.update(overrides or {})
            rest = [w for w in words[1:] if not w.startswith("--")]
            if rest:
                aliased = len(rest) >= FROM_AS_WORDS and rest[1].upper() == "AS"
                stages.append((rest[0], rest[2].lower() if aliased else None))
    index = len(stages) - 1
    while index >= 0:
        image = expand_build_vars(stages[index][0], args, strict=strict).strip("\"'")
        earlier = [i for i in range(index) if stages[i][1] == image.lower()]
        if not earlier:
            return index, image
        index = earlier[-1]
    return None


def final_base(text: str, overrides: Mapping[str, str] | None = None) -> str | None:
    """The image the last stage of a Containerfile is built on; None for scratch or unknown.

    The one reading: the check job's poll, the root `sdlc` script's stack detection and
    scripts/convert_repo.py all call this, so none can name a different parent.
    """
    found = final_stage(text, strict=False, overrides=overrides)
    if found is None or not found[1] or found[1].lower() == "scratch":
        return None
    return found[1]
