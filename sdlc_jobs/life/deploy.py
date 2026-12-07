"""`sdlc deploy`: deploy a signed release, by the deploy robot or over ssh, and verify it.

docs/lifecycle.md is the design: its `via = "robot"` path (build plan phase 5)
and its `via = "ssh"` path (phase 6), for what the robot does not take yet.

    [tool.sdlc.deploy]
    via = "robot"                 # "robot" | "ssh"
    service = "acquacotta.crunchtools.com"   # the CONTAINER name, the robot's registry key
    # for via = "ssh" only:
    host = "web"
    unit = "acquacotta.service"
    health = { port = 8080, path = "/health" }
    settle = 60
    nagios = ["ctr-acquacotta.crunchtools.com"]   # optional: the Nagios hosts to quiet

`via = "robot"` is three steps, each in a container of its own (_runner), each reading back what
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

`via = "ssh"` is the hand path made a command, run on the host over ssh with
the `ssh` credential, and only commands sdlc wrote (_remote):

    resolve   as above, and refused for a service the robot's registry names
              (one deployer per service; a registry that cannot be read is a
              2) or one the machine's connection to the host runs through
    guard     no robot ticket in flight for the service (rt)
    keep      the way back (R5), and every refusal before anything changes:
              the /srv copy clean in git and pinnable, the service running and
              labelled; then its image tagged localhost/<name>:rollback-<rev:12>
              (the newest two kept), the installed unit, its revision, its
              image id and /srv's HEAD saved
    announce  a 60-minute Nagios downtime on the service's hosts' services,
              read back (nagios). The hosts are `nagios`, or else whichever of
              ctr-<service> and <service> Nagios knows; neither is a 2
    install   the /srv copy pinned to the digest, installed, restorecon,
              pulled, daemon-reload, restarted
    verify    the unit active, the container running the digest's image id
              and labelled with the release's commit, the health probe 2xx:
              once within READY seconds, then every time for `settle`. Done
              once the record is pushed, so a rerun never rolls back under it
    record    the /srv change committed (`deploy <service> X.Y.Z (aN)`), pushed
    clear     the downtime ended once a Nagios check made after the step began
              says each service is OK; left in place, a 1, when not

install and verify undo by rollback: the saved unit, pointed at the kept
rollback image (never a tag a pull could move), installed and restarted; /srv's
copy put back to its pre-deploy commit, with a commit and push of its own if
this deploy's record was already pushed; the old image and revision verified
healthy; and the downtime ended. So a failed deploy is a 1. A rollback that
stops anywhere is a 2 whose first line is `HOST LEFT BROKEN: <service>`, the
downtime left in place.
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
    SEMVER,
    CannotRunError,
    Response,
    Tools,
    release_key,
    tool_sdlc,
)
from sdlc_jobs.life import _hosts, _nagios, _remote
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
# via = "ssh": the downtime announced, how long a restarted service has to
# answer its probe, how often it is asked, and how long Nagios has to see it OK.
DOWNTIME_MINUTES = 60
READY = 120.0
PROBE_EVERY = 5.0
GREEN_IN = 600.0


class ConfigError(CannotRunError):
    """`[tool.sdlc.deploy]` is malformed: the command cannot run (2)."""


@dataclass(frozen=True)
class Config:
    """`[tool.sdlc.deploy]` as the robot path reads it: `via`, which deployer
    takes the service ("robot" here), and `service`, the container name the
    robot's registry keys on and the ticket's `service:` line names."""

    via: str
    service: str
    # via = "ssh" alone, each checked against its shape by config().
    host: str = ""
    unit: str = ""
    port: int = 0
    path: str = ""
    settle: int = DEFAULT_SETTLE
    nagios: tuple[str, ...] = ()


def _require(ok: bool, why: str) -> None:
    if not ok:
        raise ConfigError(f"[tool.sdlc.deploy] {why}")


def config(root: Path) -> Config:
    """`[tool.sdlc.deploy]`, checked; a 1 when there is none, a 2 when it is malformed."""
    table = tool_sdlc(root).get("deploy")
    if table is None:
        raise RefusedError("this repo declares no [tool.sdlc.deploy], so it has nothing to deploy")
    _require(isinstance(table, dict), "is not a table")
    stray = sorted(set(table) - {"via", "service", *SSH_KEYS, "nagios"})
    _require(not stray, f"has keys sdlc does not know: {', '.join(stray)}")
    via, service = table.get("via"), table.get("service")
    _require(via in VIAS, f"via must be one of {', '.join(VIAS)}: {via!r}")
    named = isinstance(service, str) and SERVICE.fullmatch(service) is not None
    _require(named, f"service must be the service's container name: {service!r}")
    if via == "ssh":
        return _ssh_config(table, str(service))
    extra = ", ".join(sorted(set(table) & {*SSH_KEYS, "nagios"}))
    _require(
        not extra,
        f'{extra} mean something only to via = "ssh"; the robot\'s registry '
        'holds them for via = "robot"',
    )
    return Config(str(via), str(service))


def _ssh_config(table: Mapping[str, object], service: str) -> Config:
    """`via = "ssh"`'s keys, each its shape: parameters, never a command."""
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
    listed = table.get("nagios", [])
    nagios = tuple(listed) if isinstance(listed, list) else ()
    shapes[f"nagios must be a list of Nagios host names: {listed!r}"] = isinstance(
        listed, list
    ) and all(isinstance(n, str) and SERVICE.fullmatch(n) for n in nagios)
    for why, ok in shapes.items():
        _require(ok, why)
    return Config(
        via="ssh",
        service=service,
        host=str(host),
        unit=str(unit),
        port=int(str(port)),
        path=str(path),
        settle=int(str(settle)),
        nagios=tuple(str(n) for n in nagios),
    )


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
    """The digest is the release's: labelled with the tag's commit, signed by its release key."""
    revision = labels.get(REVISION, "")
    if revision != art.commit:
        raise RefusedError(
            f"{art.image}:{art.version} is labelled revision {revision or 'none'}, "
            f"and v{art.version} tags {art.commit}: it is not that release's image"
        )
    pem, whose = release_key(art.image)
    with TemporaryDirectory() as key_dir:
        key = Path(key_dir) / "release.pub"
        key.write_text(pem)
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
            f"{art.image}@{art.digest} does not verify against {whose}: only a signed "
            f"release digest is ever deployed"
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


def registry(http: Http) -> dict[str, object] | str:
    """The robot's registry's [service] table, or why it could not be read."""
    try:
        rows = tomllib.loads(_fetch(http, REGISTRY_URL).decode()).get("service")
    except (OSError, ValueError, CannotRunError) as exc:
        return str(exc)
    return rows if isinstance(rows, dict) else "it has no [service] table"


def check_registry(run: Run, cfg: Config, repo: str, http: Http) -> None:
    """The service is a row of the robot's registry, and the row is this repo's; a 1 otherwise.

    A registry that cannot be read is said and passed: the robot judges the
    name itself, and its refusal comes back from `wait` as a 1.
    """
    rows = registry(http)
    if not isinstance(rows, dict):
        unread = rows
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
    item: str | None = None
    # via = "ssh": how a command reaches the host (an Ssh with the run's key,
    # unless a suite stands a container in for the host), and where on it
    # systemd's units and the saved way back are.
    shell: Callable[[Run, _hosts.Host], _remote.Shell] | None = None
    systemd: str = _remote.SYSTEMD
    keep: str = _remote.KEEP
    wall: Callable[[], float] = time.time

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


# ------------------------------------------------------------------ via = "ssh"


@dataclass
class OverSsh:
    """The ssh path's steps, reading what they share from `d`."""

    d: Deploy

    # what every step reads back ----------------------------------------

    def target(self) -> tuple[Config, Artifact, _hosts.Host]:
        cfg, art = self.d.target()
        machine = self.d.hosts().host(cfg.host)
        return cfg, art, machine

    def host(self, run: Run, machine: _hosts.Host) -> _remote.Host:
        if self.d.shell is not None:
            shell = self.d.shell(run, machine)
        else:
            if machine.hostkey is None:
                raise CannotRunError(
                    f"{self.d.hosts().where} names no host.{machine.role}.hostkey: an ssh deploy "
                    f"trusts only the host key the hosts file pins"
                )
            shell = _remote.Ssh(
                machine.ssh, machine.port, run.credential("ssh"), machine.hostkey, machine.role
            )
        return _remote.Host(shell, self.d.systemd, self.d.keep)

    def nagios(self, run: Run) -> _nagios.Nagios:
        hosts = self.d.hosts()
        return _nagios.Nagios(
            hosts.need("nagios.url"),
            hosts.need("nagios.tz"),
            run.credential("nagios"),
            self.d.http,
            self.d.wall,
        )

    def quiet(self, nag: _nagios.Nagios, cfg: Config) -> list[str]:
        """The Nagios hosts whose services this deploy quiets: named, or found by the service."""
        known = nag.hosts()
        if cfg.nagios:
            missing = [n for n in cfg.nagios if n not in known]
            if missing:
                raise CannotRunError(f"Nagios knows no host {', '.join(missing)}")
            return list(cfg.nagios)
        found = [n for n in (f"ctr-{cfg.service}", cfg.service) if n in known]
        if not found:
            raise CannotRunError(
                f"Nagios knows neither ctr-{cfg.service} nor {cfg.service}: name the hosts whose "
                f"checks watch it with [tool.sdlc.deploy] nagios"
            )
        return found

    @staticmethod
    def name(art: Artifact) -> str:
        """The image's name, as its rollback tags carry it: localhost/<name>:rollback-<rev>."""
        return art.repo.rpartition("/")[2]

    def release_id(self, host: _remote.Host, art: Artifact) -> str:
        """The host's image id for the release's digest, which is what must run."""
        found = host.image_id(f"{art.image}@{art.digest}")
        if found is None:
            raise RefusedError(f"the host has no image {art.image}@{art.digest}")
        return found

    @staticmethod
    def comment(cfg: Config, art: Artifact) -> str:
        return f"sdlc deploy {cfg.service} {art.version}"

    @staticmethod
    def paths(cfg: Config, machine: _hosts.Host) -> tuple[str, str]:
        """The /srv copy, relative to srv, and its absolute path."""
        rel = f"{cfg.service}/config/{cfg.unit}"
        return rel, f"{machine.srv.rstrip('/')}/{rel}"

    # resolve, guard --------------------------------------------------------

    def resolve(self, run: Run) -> None:
        cfg, art, machine = self.target()
        run.say(f"   {art.image}:{art.version} is {art.digest}, signed, built from {art.commit}")
        if cfg.service in machine.carries:
            raise RefusedError(
                f"{cfg.service} carries this machine's connection to {machine.role}: restarting it "
                f"would cut the deploy off mid-way. Deploy it from the host itself"
            )
        rows = registry(self.d.http)
        if not isinstance(rows, dict):
            raise CannotRunError(
                f"the robot's registry could not be read ({rows}), so nothing shows {cfg.service} "
                f"has no other deployer"
            )
        if cfg.service in rows:
            raise RefusedError(
                f"{cfg.service} is in the deploy robot's registry: one deployer per service. Set "
                f'[tool.sdlc.deploy] via = "robot"'
            )
        run.say(f"   {cfg.service} is not the robot's; it goes to {machine.role} over ssh")

    def guard(self, run: Run) -> None:
        cfg, _art, _machine = self.target()
        rt, _robot = self.d.rt(run)
        for number in rt.live():
            if rt.fields(number).get("service") == cfg.service:
                raise RefusedError(
                    f"RT#{number} is a deploy robot ticket in flight for {cfg.service}: one "
                    f"deployer at a time"
                )

    # announce ----------------------------------------------------------------

    def announced(self, run: Run) -> bool:
        cfg, art, _machine = self.target()
        nag = self.nagios(run)
        return all(nag.ours(h, self.comment(cfg, art)) for h in self.quiet(nag, cfg))

    def announce(self, run: Run) -> None:
        cfg, art, _machine = self.target()
        nag = self.nagios(run)
        for name in self.quiet(nag, cfg):
            if not nag.ours(name, self.comment(cfg, art)):
                nag.schedule(name, DOWNTIME_MINUTES, self.comment(cfg, art))
            run.say(f"   {name}: {DOWNTIME_MINUTES} minutes of downtime on its services")

    # keep --------------------------------------------------------------------

    def installed(self, run: Run) -> bool:
        """The installed unit already pins this release: the way back was kept before it."""
        cfg, art, machine = self.target()
        host = self.host(run, machine)
        return _remote.pins(host.read(host.installed(cfg.unit)), art.image, art.digest)

    def keep(self, run: Run) -> None:
        cfg, art, machine = self.target()
        host = self.host(run, machine)
        rel, copy = self.paths(cfg, machine)
        dirty = host.git(machine.srv, "status", "--porcelain", "--", rel)
        if dirty.returncode != 0:
            raise CannotRunError(f"{machine.srv} is not a git repository on the host")
        if (dirty.stdout or "").strip():
            raise RefusedError(
                f"{copy} has a change git does not hold: commit or discard it, so the way back "
                f"is the committed copy"
            )
        text = host.read(copy)
        if text is None:
            raise RefusedError(f"{copy} does not exist: the unit's record is not in {machine.srv}")
        _remote.point(
            text, art.image, f"{art.image}@{art.digest}"
        )  # refuses a unit it cannot pin, before anything
        live = host.running(cfg.service)
        if live is None:
            raise RefusedError(
                f"no container {cfg.service} is running, so there is no way back to keep: start "
                f"it, or deploy it by hand"
            )
        image_id, revision = live
        if not COMMIT.fullmatch(revision):
            raise RefusedError(
                f"the running {cfg.service} carries no revision label, so nothing would show the "
                f"way back came back"
            )
        unit = host.read(host.installed(cfg.unit))
        if unit is None:
            raise RefusedError(f"{host.installed(cfg.unit)} is not installed")
        base = host.git(machine.srv, "rev-parse", "HEAD")
        if base.returncode != 0 or not COMMIT.fullmatch((base.stdout or "").strip()):
            raise CannotRunError(f"{machine.srv} has no HEAD commit on the host")
        tag = host.keep_image(image_id, self.name(art), revision)
        host.must(["mkdir", "-p", "--", host.keep])
        host.write(f"{host.keep}/{cfg.unit}", unit)
        host.write(f"{host.keep}/{cfg.unit}.revision", revision)
        host.write(f"{host.keep}/{cfg.unit}.image", image_id)
        host.write(f"{host.keep}/{cfg.unit}.base", (base.stdout or "").strip())
        run.say(f"   the way back: {tag}, and the unit as installed, in {host.keep}")

    # install -----------------------------------------------------------------

    def installed_and_running(self, run: Run) -> bool:
        cfg, art, machine = self.target()
        host = self.host(run, machine)
        live = host.running(cfg.service)
        return (
            _remote.pins(host.read(host.installed(cfg.unit)), art.image, art.digest)
            and _remote.pins(host.read(self.paths(cfg, machine)[1]), art.image, art.digest)
            and live is not None
            and live == (host.image_id(f"{art.image}@{art.digest}"), art.commit)
        )

    def install(self, run: Run) -> None:
        cfg, art, machine = self.target()
        host = self.host(run, machine)
        _rel, copy = self.paths(cfg, machine)
        text = host.read(copy)
        if text is None:
            raise RefusedError(f"{copy} does not exist")
        host.write(copy, _remote.point(text, art.image, f"{art.image}@{art.digest}"))
        host.pull(f"{art.image}@{art.digest}")
        host.install(copy, cfg.unit)
        host.restart(cfg.unit)
        run.say(f"   {cfg.unit} pinned to {art.digest} and restarted")

    # verify ------------------------------------------------------------------

    def settled(self, host: _remote.Host, cfg: Config, commit: str, image: str) -> None:
        """Running `image`, labelled `commit`, and healthy: once within READY, then every
        time it is asked for `settle`; a 1 otherwise. The label alone would pass a
        rebuild of the same commit, or :main."""
        clock, sleep = self.d.timer

        def check() -> str | None:
            """Why it is not healthy, or None."""
            if not host.active(cfg.unit):
                return f"{cfg.unit} is not active"
            live = host.running(cfg.service)
            if live is None or live[1] != commit:
                running = live[1][:12] if live else "nothing"
                return f"{cfg.service} runs revision {running or 'unlabelled'}, not {commit[:12]}"
            if live[0] != image:
                return f"{cfg.service} runs image {live[0][:12]}, not {image[:12]}"
            ok, said = host.healthy(cfg.port, cfg.path)
            return None if ok else said

        deadline = clock() + READY
        why = check()
        while why is not None:
            if clock() >= deadline:
                raise RefusedError(f"{cfg.service} did not come up within {READY:.0f}s: {why}")
            sleep(PROBE_EVERY)
            why = check()
        until = clock() + cfg.settle
        while clock() < until:
            sleep(min(PROBE_EVERY, max(until - clock(), 0)))
            why = check()
            if why is not None:
                raise RefusedError(f"{cfg.service} did not stay healthy for {cfg.settle}s: {why}")

    def verify(self, run: Run) -> None:
        cfg, art, machine = self.target()
        host = self.host(run, machine)
        self.settled(host, cfg, art.commit, self.release_id(host, art))
        run.say(f"   {cfg.service} runs {art.commit[:12]} and stayed healthy for {cfg.settle}s")

    def rollback(self, run: Run) -> None:
        """Run the kept image again under the saved unit, put /srv's record back to match,
        see the old revision healthy, and end the downtime. Anything that stops that is
        a 2 whose first words are HOST LEFT BROKEN, and the downtime stays."""
        cfg, art, machine = self.target()
        try:
            host = self.host(run, machine)
            old = self.restore(run, host, cfg, art, machine)
        except Exception as exc:  # whatever stopped it, the host is in no known state
            raise CannotRunError(
                f"HOST LEFT BROKEN: {cfg.service}: the rollback did not come back healthy: "
                f"{type(exc).__name__}: {exc}; the downtime is left in place"
            ) from exc
        run.say(f"   rolled back: {cfg.service} runs {old[:12]} again, healthy")
        try:
            nag = self.nagios(run)
            ended = sum(nag.end(h, self.comment(cfg, art)) for h in self.quiet(nag, cfg))
        except CannotRunError as exc:
            run.say(f"   the downtime could not be ended, and runs out by itself: {exc}")
        else:
            run.say(f"   {ended} downtime window(s) ended")

    def restore(
        self, run: Run, host: _remote.Host, cfg: Config, art: Artifact, machine: _hosts.Host
    ) -> str:
        """The rollback itself; the revision it put back."""
        rel, _copy = self.paths(cfg, machine)
        saved = f"{host.keep}/{cfg.unit}"
        text = host.read(saved)
        old = (host.read(f"{saved}.revision") or "").strip()
        image = (host.read(f"{saved}.image") or "").strip()
        base = (host.read(f"{saved}.base") or "").strip()
        _saved(text is not None and all(COMMIT.fullmatch(v) for v in (old, base)), host.keep)
        tag = f"localhost/{self.name(art)}:rollback-{old[: _remote.TAG_SUFFIX]}"
        if not image or host.image_id(tag) != image:
            raise CannotRunError(f"{tag} is not the image that ran before")
        # The saved unit, run on the kept image: its own reference may be a tag a
        # pull would move to the release just rolled back.
        host.write(f"{saved}.rollback", _remote.point(text or "", art.image, tag))
        host.install(f"{saved}.rollback", cfg.unit)
        # The record says what runs: back to before this deploy, and a record this
        # deploy already pushed is reverted by a commit of its own.
        host.must(["git", "-C", machine.srv, "checkout", base, "--", rel])
        if (host.git(machine.srv, "status", "--porcelain", "--", rel).stdout or "").strip():
            item = f" ({self.d.item})" if self.d.item else ""
            message = f"rollback {cfg.service} to {old[:12]}{item}"
            host.must(["git", "-C", machine.srv, "commit", "--quiet", "-m", message, "--", rel])
            host.must(["git", "-C", machine.srv, "push", "--quiet"])
            run.say(f"   {machine.srv}: {message}, pushed")
        host.restart(cfg.unit)
        self.settled(host, cfg, old, image)
        return old

    # record ------------------------------------------------------------------

    def recorded(self, run: Run) -> bool:
        cfg, art, machine = self.target()
        host = self.host(run, machine)
        rel, _copy = self.paths(cfg, machine)
        head = host.git(machine.srv, "show", f"HEAD:{rel}")
        dirty = host.git(machine.srv, "status", "--porcelain", "--", rel)
        ahead = host.git(machine.srv, "rev-list", "--count", "@{upstream}..HEAD")
        return (
            head.returncode == 0
            and _remote.pins(head.stdout, art.image, art.digest)
            and not (dirty.stdout or "").strip()
            and ahead.returncode == 0
            and (ahead.stdout or "").strip() == "0"
        )

    def record(self, run: Run) -> None:
        cfg, art, machine = self.target()
        host = self.host(run, machine)
        rel, _copy = self.paths(cfg, machine)
        item = f" ({self.d.item})" if self.d.item else ""
        message = f"deploy {cfg.service} {art.version}{item}"
        if (host.git(machine.srv, "status", "--porcelain", "--", rel).stdout or "").strip():
            host.must(["git", "-C", machine.srv, "commit", "--quiet", "-m", message, "--", rel])
        host.must(["git", "-C", machine.srv, "push", "--quiet"])
        run.say(f"   {machine.srv}: {message}, pushed")

    # clear -------------------------------------------------------------------

    def cleared(self, run: Run) -> bool:
        cfg, art, _machine = self.target()
        nag = self.nagios(run)
        return not any(nag.ours(h, self.comment(cfg, art)) for h in self.quiet(nag, cfg))

    def clear(self, run: Run) -> None:
        cfg, art, _machine = self.target()
        nag = self.nagios(run)
        names = self.quiet(nag, cfg)
        # Only a check made after now speaks for what runs: this is after the restart.
        since = int(self.d.wall() * 1000)

        def green() -> bool:
            return not any(nag.red(h, since) for h in names)

        try:
            runner.wait_for(
                green,
                Wait(f"Nagios to see {cfg.service} OK", nag.url, GREEN_IN, POLL),
                self.d.timer,
            )
        except runner.WaitExpiredError:
            red = [line for h in names for line in nag.red(h, since)]
            raise RefusedError(
                f"{cfg.service} is deployed and verified, and Nagios still says:\n"
                + "\n".join(red)
                + f"\nthe downtime is left in place for its {DOWNTIME_MINUTES} minutes"
            ) from None
        ended = sum(nag.end(h, self.comment(cfg, art)) for h in names)
        run.say(f"   Nagios sees {cfg.service} OK; {ended} downtime window(s) ended")
        run.result = {
            "repo": art.repo,
            "version": art.version,
            "commit": art.commit,
            "digest": art.digest,
            "service": cfg.service,
            "host": cfg.host,
        }


def _saved(ok: bool, keep: str) -> None:
    if not ok:
        raise CannotRunError(f"no saved unit and revision in {keep} to put back")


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


def ssh_steps(d: Deploy) -> list[Step]:
    """The ssh path's steps, each declaring the one credential it reads."""
    o = OverSsh(d)
    return [
        Step("resolve", o.resolve),
        Step("guard", o.guard, needs=("rt",)),
        # keep refuses what it cannot keep before anything is announced or changed.
        Step("keep", o.keep, done=o.installed, needs=("ssh",)),
        Step("announce", o.announce, done=o.announced, needs=("nagios",)),
        # install and verify roll back, and end the downtime when that comes back.
        Step(
            "install",
            o.install,
            done=o.installed_and_running,
            undo=o.rollback,
            needs=("ssh", "nagios"),
        ),
        # Once the record is pushed, verify passed: a rerun must never roll back
        # under a record that says the release runs.
        Step("verify", o.verify, done=o.recorded, undo=o.rollback, needs=("ssh", "nagios")),
        Step("record", o.record, done=o.recorded, needs=("ssh",)),
        Step("clear", o.clear, done=o.cleared, needs=("nagios",)),
    ]


def via(root: Path) -> str:
    """The path the repo declares, read loosely: config() is what refuses a bad one."""
    try:
        table = tool_sdlc(root).get("deploy")
    except CannotRunError:
        return "robot"
    return "ssh" if isinstance(table, dict) and table.get("via") == "ssh" else "robot"


def steps(d: Deploy) -> list[Step]:
    """resolve, ticket, wait for the robot; ssh_steps for via = "ssh"."""
    if via(d.root) == "ssh":
        return ssh_steps(d)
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
    p.add_argument("--item", help="the Ashigaru item, aN, for the /srv commit of an ssh deploy")
    args = p.parse_args(argv)
    if args.version is not None and not SEMVER.fullmatch(args.version):
        raise CannotRunError(f"--version wants X.Y.Z, not {args.version!r}")
    if args.item is not None and not re.fullmatch(r"a[1-9][0-9]*", args.item):
        raise CannotRunError(f"--item wants aN, not {args.item!r}")
    d.version, d.item = args.version, args.item
    return runner.main("deploy", argv, steps(d), args)
