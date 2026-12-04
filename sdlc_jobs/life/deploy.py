"""`sdlc deploy`: hand a signed release to the deploy robot and wait for its verdict.

docs/lifecycle.md is the design; this is its `via = "robot"` path (build plan
phase 5). `via = "ssh"` is parsed and refused as not built yet until phase 6.

    [tool.sdlc.deploy]
    via = "robot"                 # "robot" | "ssh"
    service = "acquacotta.crunchtools.com"   # the CONTAINER name, the robot's registry key
    # for via = "ssh" only:
    host = "web"
    unit = "acquacotta.service"
    health = { port = 8080, path = "/health" }
    settle = 60

Three steps, each in a container of its own (_runner), each reading back what
it needs rather than trusting an earlier one:

    resolve   the digest quay.io/crunchtools/<repo>:X.Y.Z names, signed by the
              fleet key, labelled with the commit tag vX.Y.Z names; and the
              service in the robot's registry for this repo, when the
              registry can be read. No credential. Every step verifies the
              release again: it runs in a container of its own.
    ticket    a ticket in flight (new or open) whose body names this service
              and commit is adopted; one naming another commit is a refusal;
              otherwise a fresh `Deploy` ticket, under the Desk's subject. A
              resolved or stalled ticket is history, never adopted.
    wait      on the ticket this run filed or adopted, until the robot answers.
              Resolved, with the robot's NEWEST comment saying "Deployed." of
              this commit and a digest that is the release's, or "Already
              deployed." of it (which names no digest, reported unproven), is
              a 0; resolved
              without it (a person closed it) is a 1, because that is not a
              deploy; stalled is a 1 with the robot's last word; still `new`
              after five minutes is a 2: the robot is not reading its queue.

The ticket's body is the robot's contract (crunchtools/deployer, "Ticket
format"): `service:`, `repo:` and `commit:` (all forty characters), nothing
else. Its subject is the Desk's (`Deploy <service> <version>`), so the Desk's
own filing and this one find each other.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import time
import tomllib
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from sdlc_jobs._core import (
    DIGEST,
    FLEET_PUBLIC_KEY,
    SEMVER,
    CannotRunError,
    Response,
    Tools,
    tool_sdlc,
)
from sdlc_jobs.life import _hosts
from sdlc_jobs.life import _runner as runner
from sdlc_jobs.life._runner import RefusedError, Run, Step, Wait
from sdlc_jobs.life.release import origin_repo

ORG = "crunchtools"
REVISION = "org.opencontainers.image.revision"
COMMIT = re.compile(r"[0-9a-f]{40}")
# The robot's registry key: a podman container name, which may carry dots.
SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
ROLE = re.compile(r"[a-z][a-z0-9-]*")  # as the hosts file's [host.<role>]
UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]*\.service")
HEALTH_PATH = re.compile(r"/[A-Za-z0-9/._-]*")
VIAS = ("robot", "ssh")
SSH_KEYS = ("host", "unit", "health", "settle")
PORT_MAX = 65535
DEFAULT_SETTLE = 60
# How long skopeo, cosign or git may take to answer, and how many tickets a search reads.
TOOL_TIMEOUT = 120
PAGE = 50
SEARCH_PAGES = 20
HTTP_OK = 200
HTTP_REDIRECT = 300

# Where the robot's registry is reviewed and kept. Read when it can be, so a
# wrong service name is refused here, before a ticket the robot would refuse;
# when it cannot be read, the robot's own refusal is the check.
REGISTRY_URL = "https://raw.githubusercontent.com/crunchtools/deployer/main/deploy/services.toml"
RT_API = "/REST/2.0"
ATTACHMENT_FIELDS = "fields=Content,ContentType"
# How long a ticket may sit `new` before the robot is taken not to be reading
# its queue, and how long a ticket it took may take: its build wait, a
# pre-deploy dump, `ready` and `settle` together.
NEW_FOR = 300.0
ANSWER_IN = 1800.0
POLL = 15.0
# Statuses: the robot's working ones, its verdicts, and what RT has besides.
WORKING = ("new", "open")
LIVE = ("new", "open")


class ConfigError(CannotRunError):
    """`[tool.sdlc.deploy]` is malformed: the command cannot run (2)."""


@dataclass(frozen=True)
class Config:
    """`[tool.sdlc.deploy]` as the robot path reads it: `via`, which deployer
    takes the service ("robot" here), and `service`, the container name the
    robot's registry keys on and the ticket's `service:` line names."""

    via: str
    service: str


def _require(ok: bool, why: str) -> None:
    if not ok:
        raise ConfigError(f"[tool.sdlc.deploy] {why}")


def config(root: Path) -> Config:
    """`[tool.sdlc.deploy]`, checked; a 1 when there is none, a 2 when it is malformed."""
    table = tool_sdlc(root).get("deploy")
    if table is None:
        raise RefusedError("this repo declares no [tool.sdlc.deploy], so it has nothing to deploy")
    _require(isinstance(table, dict), "is not a table")
    stray = sorted(set(table) - {"via", "service", *SSH_KEYS})
    _require(not stray, f"has keys sdlc does not know: {', '.join(stray)}")
    via, service = table.get("via"), table.get("service")
    _require(via in VIAS, f"via must be one of {', '.join(VIAS)}: {via!r}")
    named = isinstance(service, str) and SERVICE.fullmatch(service) is not None
    _require(named, f"service must be the service's container name: {service!r}")
    if via == "ssh":
        _ssh_shape(table)
        raise CannotRunError(
            'via = "ssh" is not built yet (docs/lifecycle.md, build plan phase 6); '
            "move the service into the robot's registry, or deploy it by hand"
        )
    extra = ", ".join(sorted(set(table) & set(SSH_KEYS)))
    _require(
        not extra,
        f'{extra} mean something only to via = "ssh"; the robot\'s registry '
        'holds them for via = "robot"',
    )
    return Config(str(via), str(service))


def _ssh_shape(table: Mapping[str, object]) -> None:
    """The ssh keys' shape, so a malformed one is said now rather than in phase 6."""
    health = table.get("health")
    if not isinstance(health, dict) or set(health) != {"port", "path"}:
        raise ConfigError('[tool.sdlc.deploy] health must be { port = N, path = "/..." }')
    host, unit, port, path = table.get("host"), table.get("unit"), health["port"], health["path"]
    settle = table.get("settle", DEFAULT_SETTLE)
    shapes = {
        f"host must be a role: {host!r}": isinstance(host, str) and bool(ROLE.fullmatch(host)),
        f"unit must be a .service: {unit!r}": isinstance(unit, str) and bool(UNIT.fullmatch(unit)),
        f"health.port must be a port: {port!r}": type(port) is int and 0 < port <= PORT_MAX,
        f"health.path must match {HEALTH_PATH.pattern}": isinstance(path, str)
        and bool(HEALTH_PATH.fullmatch(path)),
        f"settle must be whole seconds: {settle!r}": type(settle) is int and settle > 0,
    }
    for why, ok in shapes.items():
        _require(ok, why)


# ------------------------------------------------------------------ the artifact


@dataclass(frozen=True)
class Artifact:
    repo: str  # crunchtools/<name>
    version: str
    commit: str  # the commit vX.Y.Z tags, forty characters
    digest: str  # what quay.io/crunchtools/<name>:X.Y.Z names

    @property
    def image(self) -> str:
        return f"quay.io/{self.repo}"


class Registry:
    """skopeo, cosign and git: what the artifact is read from. Suites pass a fake."""

    def __init__(self, tools: Tools | None = None) -> None:
        self.tools = tools or Tools()

    def run(self, argv: list[str]) -> subprocess.CompletedProcess[str]:
        return self.tools.run(argv, timeout=TOOL_TIMEOUT)


def inspect(reg: Registry, ref: str) -> dict | None:
    """`skopeo inspect` of ref: None when it does not exist, a 2 when it cannot be read."""
    proc = reg.run(["skopeo", "inspect", f"docker://{ref}"])
    if proc.returncode != 0:
        err = (proc.stderr or "").strip()
        if re.search(r"manifest unknown|not found|name unknown", err, re.IGNORECASE):
            return None
        last = err.splitlines()[-1] if err else "no output"
        raise CannotRunError(f"cannot read {ref}: {last}")
    try:
        doc = json.loads(proc.stdout or "")
    except ValueError as exc:
        raise CannotRunError(f"skopeo inspect of {ref} is not JSON: {exc}") from exc
    if not isinstance(doc, dict):
        raise CannotRunError(f"skopeo inspect of {ref} is not an object")
    labels = doc.get("Labels")
    if not isinstance(labels, dict) or not all(isinstance(v, str) for v in labels.values()):
        raise CannotRunError(f"skopeo inspect of {ref} has no Labels table of text")
    digest = doc.get("Digest")
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise CannotRunError(f"skopeo inspect of {ref} names no digest: {digest!r}")
    return doc


def tags(reg: Registry, repo: str) -> dict[str, str]:
    """Each release tag's version and the commit it names, peeled for an annotated tag."""
    proc = reg.run(["git", "ls-remote", "--tags", f"https://github.com/{repo}"])
    if proc.returncode != 0:
        raise CannotRunError(f"cannot list {repo}'s tags: {(proc.stderr or '').strip()}")
    listed = (line.partition("\t") for line in (proc.stdout or "").splitlines())
    refs = {name: sha for sha, _, name in listed}
    found = {}
    for name, sha in refs.items():
        version = name.removeprefix("refs/tags/v")
        if name.startswith("refs/tags/v") and SEMVER.fullmatch(version):
            found[version] = refs.get(f"{name}^{{}}") or sha
    return found


def _semver(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def artifact(reg: Registry, repo: str, version: str | None) -> tuple[Artifact, dict]:
    """The release `version`, or the newest release tag, and its image's labels, read back.

    The version comes from the tag, never from a label: an image inherits its
    base's `version` labels. Without one, the newest vX.Y.Z tag is the release
    only when quay's X.Y.Z is the digest `:latest` names, which `promote` moved
    it to from the default branch; anything else is a 1 that asks for --version.
    """
    released = tags(reg, repo)
    newest = version is None
    version = version or max(released, key=_semver, default="")
    commit = released.get(version)
    if commit is None:
        raise RefusedError(f"{repo} has no tag v{version or 'X.Y.Z'}: no release to deploy")
    if not COMMIT.fullmatch(commit):
        raise CannotRunError(f"v{version} names {commit!r}, which is no commit")
    ref = f"quay.io/{repo}:{version}"
    doc = inspect(reg, ref)
    if doc is None:
        raise RefusedError(f"{ref} does not exist: v{version} was tagged and never published")
    if newest:
        latest = inspect(reg, f"quay.io/{repo}:latest")
        if latest is None or latest["Digest"] != doc["Digest"]:
            raise RefusedError(
                f"the newest tag is v{version}, and :latest is not its image: name the release "
                f"to deploy with --version"
            )
    return Artifact(repo, version, commit, doc["Digest"]), doc["Labels"]


def platforms(reg: Registry, art: Artifact) -> set[str]:
    """The release's digest and, for an index, each platform manifest's: what may run it."""
    proc = reg.run(["skopeo", "inspect", "--raw", f"docker://{art.image}@{art.digest}"])
    if proc.returncode != 0:
        raise CannotRunError(f"cannot read {art.image}@{art.digest}: {(proc.stderr or '').strip()}")
    try:
        doc = json.loads(proc.stdout or "")
    except ValueError as exc:
        raise CannotRunError(f"the manifest of {art.image}@{art.digest} is not JSON") from exc
    listed = doc.get("manifests", []) if isinstance(doc, dict) else []
    found = {m.get("digest") for m in listed if isinstance(m, dict)}
    return {art.digest} | {d for d in found if isinstance(d, str) and DIGEST.fullmatch(d)}


def verify(reg: Registry, art: Artifact, labels: Mapping[str, str]) -> None:
    """The digest is the release's: labelled with the tag's commit, signed by the fleet key."""
    revision = labels.get(REVISION, "")
    if revision != art.commit:
        raise RefusedError(
            f"{art.image}:{art.version} is labelled revision {revision or 'none'}, "
            f"and v{art.version} tags {art.commit}: it is not that release's image"
        )
    with TemporaryDirectory() as key_dir:
        key = Path(key_dir) / "fleet.pub"
        key.write_text(FLEET_PUBLIC_KEY)
        proc = reg.run(
            [
                "cosign",
                "verify",
                "--insecure-ignore-tlog",
                "--key",
                str(key),
                f"{art.image}@{art.digest}",
            ]
        )
    if proc.returncode == 0:
        return
    err = (proc.stderr or "").strip()
    if re.search(
        r"no (matching )?signatures|signature.*(invalid|mismatch)|failed to verify",
        err,
        re.IGNORECASE,
    ):
        raise RefusedError(
            f"{art.image}@{art.digest} is not signed by the fleet's release key: only a "
            f"digest `promote` signed is ever deployed"
        )
    raise CannotRunError(f"cosign could not verify {art.image}@{art.digest}: {err[-400:]}")


# ------------------------------------------------------------------ the robot's registry


# One HTTP request: method, https URL, headers, body. Tools.http, through the
# jobs' one opener (_github.SafeRedirect); suites pass a fake.
Http = Callable[[str, str, Mapping[str, str], bytes | None], Response]


def _http() -> Http:
    return Tools().http


def _fetch(http: Http, url: str) -> bytes:
    answer = http("GET", url, {"User-Agent": "sdlc-deploy"}, None)
    if answer.status != HTTP_OK:
        raise OSError(f"{url} answered {answer.status}")
    return answer.body


def check_registry(run: Run, cfg: Config, repo: str, http: Http) -> None:
    """The service is a row of the robot's registry, and the row is this repo's; a 1 otherwise.

    A registry that cannot be read is said and passed: the robot judges the
    name itself, and its refusal comes back from `wait` as a 1.
    """
    try:
        rows = tomllib.loads(_fetch(http, REGISTRY_URL).decode()).get("service")
        unread = "" if isinstance(rows, dict) else "it has no [service] table"
    except (OSError, ValueError, CannotRunError) as exc:
        rows, unread = None, str(exc)
    if unread or not isinstance(rows, dict):
        run.say(
            f"   the robot's registry could not be read ({unread}); it will judge {cfg.service}"
        )
        return
    row = rows.get(cfg.service)
    if not isinstance(row, dict):
        ours = sorted(n for n, r in rows.items() if isinstance(r, dict) and r.get("repo") == repo)
        hint = f"; {repo}'s row is {', '.join(ours)}" if ours else f"; it has no row for {repo}"
        raise RefusedError(
            f"service {cfg.service!r} is not in the deploy robot's registry{hint}. The service is "
            f"the CONTAINER name the registry keys on: fix [tool.sdlc.deploy] service"
        )
    if row.get("repo") != repo:
        raise RefusedError(
            f"the robot's registry row {cfg.service!r} deploys {row.get('repo')!r}, not {repo}"
        )
    run.say(f"   {cfg.service} is in the robot's registry for {repo}")


# ------------------------------------------------------------------ RT


class Rt:
    """RT's REST2, with the `rt` credential, in the hosts file's queue."""

    def __init__(self, url: str, queue: str, token: str, http: Http) -> None:
        self.url, self.queue, self.token, self.http = url.rstrip("/"), queue, token, http

    def _call(self, path: str, body: object = None) -> object:
        where = path.split("?", maxsplit=1)[0]
        headers = {
            "Authorization": f"token {self.token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "sdlc-deploy",
        }
        payload = None if body is None else json.dumps(body).encode()
        answer = self.http(
            "GET" if body is None else "POST", f"{self.url}{RT_API}{path}", headers, payload
        )
        if not HTTP_OK <= answer.status < HTTP_REDIRECT:
            raise CannotRunError(f"RT answered {answer.status} to {where}")
        try:
            return json.loads(answer.body or b"null")
        except ValueError as exc:
            raise CannotRunError(f"RT's answer to {where} is not JSON: {exc}") from exc

    def _items(self, path: str) -> list[Mapping[str, object]]:
        found = self._call(path)
        items = found.get("items") if isinstance(found, Mapping) else None
        if not isinstance(items, list):
            raise CannotRunError(f"RT's answer to {path.split('?', maxsplit=1)[0]} has no items")
        return [i for i in items if isinstance(i, Mapping)]

    def _every(self, path: str, params: Mapping[str, object]) -> list[Mapping[str, object]]:
        """Every page of a listing, up to SEARCH_PAGES; a listing cut short is a 2.

        A check that refuses on what it finds must see the last item as
        surely as the first, so nothing here stops early.
        """
        out: list[Mapping[str, object]] = []
        for page in range(1, SEARCH_PAGES + 1):
            query = urllib.parse.urlencode({**params, "per_page": PAGE, "page": page})
            items = self._items(f"{path}?{query}")
            out += items
            if len(items) < PAGE:
                return out
        raise CannotRunError(f"RT's {path.split('?', maxsplit=1)[0]} ran past {SEARCH_PAGES} pages")

    def search(self, where: str) -> list[int]:
        """The id of each queue ticket TicketSQL `where` matches, newest first."""
        params = {
            "query": f"Queue = '{self.queue}' AND {where}",
            "orderby": "id",
            "order": "DESC",
            "fields": "Status",
        }
        items = self._every("/tickets", params)
        ids = [item.get("id") for item in items]
        return [n for n in map(_number, ids) if n is not None]

    def live(self) -> list[int]:
        """The queue's tickets the robot has yet to answer: new or open."""
        return self.search("(" + " OR ".join(f"Status = '{status}'" for status in LIVE) + ")")

    def file(self, subject: str, content: str) -> int:
        body = {
            "Queue": self.queue,
            "Subject": subject,
            "Content": content,
            "ContentType": "text/plain",
        }
        found = self._call("/ticket", body)
        number = _number(found.get("id") if isinstance(found, Mapping) else None)
        if number is None:
            raise CannotRunError("RT filed the ticket and answered with no id")
        return number

    def status(self, number: int) -> str:
        found = self._call(f"/ticket/{number}?fields=Status")
        status = found.get("Status") if isinstance(found, Mapping) else None
        if not isinstance(status, str):
            raise CannotRunError(f"RT#{number} has no status")
        return status

    def _history(self, number: int) -> list[Mapping[str, object]]:
        params = {"fields": "Type,Creator", "fields[Creator]": "Name"}
        return self._every(f"/ticket/{number}/history", params)

    def _said(self, tid: int) -> str:
        parts = self._items(f"/transaction/{tid}/attachments?{ATTACHMENT_FIELDS}")
        return "".join(_text(p) for p in parts if p.get("ContentType") == "text/plain")

    def fields(self, number: int) -> dict[str, str]:
        """The ticket's body as the robot reads it: `key: value` lines of its first message."""
        history = self._history(number)
        made = next((tx.get("id") for tx in history if tx.get("Type") == "Create"), None)
        tid = _number(made)
        if tid is None:
            raise CannotRunError(f"RT#{number} has no creating transaction to read its body from")
        text = self._said(tid)
        pairs = (line.partition(":") for line in text.splitlines())
        return {k.strip().lower(): v.strip() for k, sep, v in pairs if sep}

    def last_said_by(self, number: int, who: str) -> str | None:
        """What `who` last commented or replied on the ticket, every history page read."""
        history = self._history(number)
        theirs = [
            tx.get("id")
            for tx in history
            if tx.get("Type") in ("Comment", "Correspond") and _creator(tx) == who
        ]
        tid = _number(theirs[-1]) if theirs else None
        return None if tid is None else self._said(tid)


def _creator(tx: Mapping[str, object]) -> str:
    """A transaction's creator's name, given as an object (fields[Creator]) or a bare name."""
    creator = tx.get("Creator")
    return str(creator.get("Name", "") if isinstance(creator, Mapping) else creator or "")


def _number(value: object) -> int | None:
    """RT gives an id as a number, or as a string of digits."""
    digits = isinstance(value, str) and value.isdigit()
    return int(str(value)) if digits else value if type(value) is int else None


def _text(part: Mapping[str, object]) -> str:
    """An attachment's Content, which REST2 gives base64-encoded."""
    raw = part.get("Content")
    if not isinstance(raw, str):
        return ""
    try:
        return base64.b64decode(raw, validate=True).decode(errors="replace")
    except ValueError:
        return raw


def subject(cfg: Config, art: Artifact) -> str:
    """The Desk's subject (ashigaru desk/cuts.py), so its filing and this one are one ticket."""
    return f"Deploy {cfg.service} {art.version}"


def body(cfg: Config, art: Artifact) -> str:
    """The robot's ticket body: those three fields and nothing else."""
    return f"service: {cfg.service}\nrepo: {art.repo}\ncommit: {art.commit}\n"


# ------------------------------------------------------------------ the verdict


def proof(said: str | None, art: Artifact) -> str | None:
    """The robot's newest comment, when it says this commit is running and verified.

    The deployer resolves with "Deployed. <unit> is running <commit:7> (built
    from <revision:12>, ...", or "Already deployed. <unit> was already running
    <commit:7> ..." when the service was on it. `said` is the robot's newest
    comment, by its RT user alone: an older "Deployed." under a newer refusal
    proves nothing, nor does anyone else's comment, and a ticket a person
    resolved is no deploy.
    """
    words = (said or "").lstrip()
    if words.startswith("Deployed.") and f"built from {art.commit[:12]}" in words:
        return words
    if words.startswith("Already deployed.") and f"running {art.commit[:7]}" in words:
        return words
    return None


def robot_digest(text: str) -> str | None:
    m = re.search(r"digest (sha256:[0-9a-f]{64})", text)
    return m[1] if m else None


# ------------------------------------------------------------------ the steps


# What the ticket step says of the ticket it filed or adopted; the wait step,
# in a container of its own, reads it back from the run's journal.
CHOSEN = re.compile(r"   (?:filed|adopted) RT#([0-9]+)\b")


@dataclass
class Deploy:
    """What the steps share: where they read from. Suites replace each."""

    root: Path
    repo: str  # crunchtools/<name>
    version: str | None
    reg: Registry
    http: Http = field(default_factory=_http)
    hosts: Callable[[], _hosts.Hosts] = _hosts.load
    timer: tuple[Callable[[], float], Callable[[float], None]] = (time.monotonic, time.sleep)

    def target(self) -> tuple[Config, Artifact]:
        """The config and the release, verified again: each step runs in its own container,
        so none takes an earlier step's word for the digest it acts on."""
        cfg = config(self.root)
        art, labels = artifact(self.reg, self.repo, self.version)
        verify(self.reg, art, labels)
        return cfg, art

    def rt(self, run: Run) -> tuple[Rt, str]:
        """RT, and the robot's RT user: without it nothing could prove a deploy, so a 2 at once."""
        hosts = self.hosts()
        robot = hosts.need("rt.robot")
        rt = Rt(hosts.need("rt.url"), hosts.need("rt.queue"), run.credential("rt"), self.http)
        return rt, robot

    # resolve -----------------------------------------------------------

    def resolve(self, run: Run) -> None:
        cfg, art = self.target()
        run.say(f"   {art.image}:{art.version} is {art.digest}, signed, built from {art.commit}")
        check_registry(run, cfg, art.repo, self.http)

    # ticket ------------------------------------------------------------

    def filed(self, run: Run) -> bool:
        """A ticket in flight for this release is adopted; one for another is a refusal.

        In flight is new or open, and the body is what is matched, as the
        robot reads it: `service:` and `commit:`. A resolved or stalled
        ticket is history, never this run's deploy, so it is never adopted:
        a rollback, a retry after a hand-closed ticket or after a stall all
        file a ticket of their own.
        """
        cfg, art = self.target()
        rt, _robot = self.rt(run)
        ours: list[tuple[int, str]] = []
        others: list[tuple[int, str]] = []
        for number in rt.live():
            asked = rt.fields(number)
            if asked.get("service") != cfg.service:
                continue
            same = asked.get("commit") == art.commit and asked.get("repo") == art.repo
            (ours if same else others).append((number, asked.get("commit", "unnamed")))
        # Every live ticket is read before anything is adopted: one for this
        # release does not hide another commit in flight beside it.
        if others:
            number, commit = others[0]
            raise RefusedError(
                f"RT#{number} is already in flight for {cfg.service} (commit {commit[:12]}): "
                f"one deploy at a time; wait for it, then run this again"
            )
        if ours:
            run.say(f"   adopted RT#{ours[0][0]}, in flight for this release")
        return bool(ours)

    def file(self, run: Run) -> None:
        cfg, art = self.target()
        rt, _robot = self.rt(run)
        mine = subject(cfg, art)
        number = rt.file(mine, body(cfg, art))
        run.say(f"   filed RT#{number}: {mine}")
        # A token that cannot see the queue's tickets would find nothing in
        # flight and file anyway: what it filed must show in a search.
        if number not in rt.search(f"id = {number}"):
            raise CannotRunError(
                f"RT#{number} was filed, and a search of {rt.queue} does not show it: this RT "
                f"user cannot see the queue's tickets, so nothing in flight could be seen either"
            )

    # wait --------------------------------------------------------------

    def chosen(self, run: Run, rt: Rt, cfg: Config, art: Artifact) -> int:
        """The ticket this run filed or adopted, from its journal, or the one in flight."""
        said = run.journal.printed if run.journal is not None else []
        for line in reversed(said):
            m = CHOSEN.match(line)
            if m:
                return int(m[1])
        for number in rt.live():
            asked = rt.fields(number)
            if (asked.get("service"), asked.get("commit")) == (cfg.service, art.commit):
                return number
        raise CannotRunError(
            f"no ticket this run filed or adopted for {cfg.service} {art.version}, and none in "
            f"flight: run `sdlc deploy` again, which files one"
        )

    def wait(self, run: Run) -> None:
        cfg, art = self.target()
        rt, robot = self.rt(run)
        number = self.chosen(run, rt, cfg, art)
        where = f"{rt.url}/Ticket/Display.html?id={number}"
        clock, _ = self.timer
        started = clock()

        def answered() -> str | None:
            status = rt.status(number)
            if status == "new" and clock() - started >= NEW_FOR:
                raise runner.WaitExpiredError(
                    f"RT#{number} is still new after {NEW_FOR:.0f}s: the deploy robot is not "
                    f"reading its queue\n{where}"
                )
            return None if status in WORKING else status

        status = runner.wait_for(
            answered, Wait(f"the robot to answer RT#{number}", where, ANSWER_IN, POLL), self.timer
        )
        last = rt.last_said_by(number, robot)
        if status == "stalled":
            raise RefusedError(_stalled(number, cfg, last))
        if status != "resolved":
            raise RefusedError(f"RT#{number} was {status}, not deployed\n{where}")
        said = proof(last, art)
        if said is None:
            raise RefusedError(
                f"RT#{number} is resolved, and the robot's last word is not that it deployed "
                f"{art.commit[:12]}: a ticket closed by hand is not a deploy. Nothing is known to "
                f"be running v{art.version}; `sdlc deploy` again files a new ticket\n{where}"
            )
        running = robot_digest(said)
        if running is None and said.startswith("Deployed."):
            raise RefusedError(
                f"RT#{number}: the robot says it deployed {art.commit[:12]} and names no digest, "
                f"so nothing shows it runs the signed release {art.digest}\n{where}"
            )
        if running is not None and running not in platforms(self.reg, art):
            raise RefusedError(
                f"RT#{number}: the robot reports running {running}, and the signed release "
                f"v{art.version} is {art.digest}: what runs is not what was verified\n{where}"
            )
        run.say(f"   RT#{number}: {said.strip().splitlines()[0]}")
        if running is None:
            run.say("   the robot named no digest, so the running digest is unproven")
        run.result = {
            "repo": art.repo,
            "version": art.version,
            "commit": art.commit,
            "digest": art.digest,
            "service": cfg.service,
            "ticket": f"RT#{number}",
            "running": running,
        }


def _stalled(number: int, cfg: Config, last: str | None) -> str:
    """The robot's last comment, the service's own output on it, and what it means."""
    said = last.strip() if last else "the ticket carries no comment from the robot"
    if "is not in the registry" in said:
        return (
            f"RT#{number}: the robot refused {cfg.service!r}, which is not in its registry. The "
            f"service is the CONTAINER name the registry keys on: fix [tool.sdlc.deploy] service "
            f"and run `sdlc deploy` again, which files a new ticket\n{said}"
        )
    return f"RT#{number} was handed back by the robot, and nothing it deployed stayed:\n{said}"


def steps(d: Deploy) -> list[Step]:
    """resolve, ticket, wait, in that order; only ticket and wait read the rt credential."""
    return [
        Step("resolve", d.resolve),
        Step("ticket", d.file, done=d.filed, needs=("rt",)),
        Step("wait", d.wait, needs=("rt",)),
    ]


def main(argv: list[str], d: Deploy | None = None) -> int:
    """`sdlc life deploy [--version X.Y.Z]`; `d` is what the steps read from, a fake in suites."""
    if d is None:
        repo = origin_repo()
        if repo.partition("/")[0] != ORG:
            raise CannotRunError(f"{repo} is not a {ORG} repo, so it has no quay.io/{ORG} image")
        d = Deploy(Path.cwd(), repo, None, Registry())
    p = runner.parser("deploy", steps(d))
    p.add_argument("--version", help="X.Y.Z to deploy (default: the newest vX.Y.Z, if :latest)")
    args = p.parse_args(argv)
    if args.version is not None and not SEMVER.fullmatch(args.version):
        raise CannotRunError(f"--version wants X.Y.Z, not {args.version!r}")
    d.version = args.version
    return runner.main("deploy", argv, steps(d), args)
