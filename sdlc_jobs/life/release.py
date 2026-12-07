"""`sdlc release`: the normal path to a published image (docs/lifecycle.md).

Replaces josui-land-release and every hand dispatch. Seven steps, each in a
container of its own with only the credentials it declares, and each
idempotent: it asks the forge whether its result is already there and goes on
when it is, so running the command again is how it resumes.

    identify   origin's URL, parsed strictly, confirmed by GET /repos
    preflight  the default branch at origin's head, a non-empty Unreleased or a
               changelog.d fragment, a version newer than the newest tag,
               `_bump.release_edits`' refusal, and the constitution's R4 on the
               CHANGELOG the release would write, seen here before anything is
               dispatched
    lease      the Desk's release lease, the one its own cuts take
    dispatch   ci.yml with version, item and includes; the one run it started
    pr         the App's release PR on ashigaru/release-X.Y.Z, and its
               required checks
    merged     squash, pinned to the head whose checks passed
    image      the push run on the merge, the tag on the merge commit, the
               GitHub Release, and each image's X.Y.Z and latest one signed digest

Each step that reads github also declares openbao, the key whose only use on
the OpenBao host is to mint: the launcher mounts it only when the hosts file's
[openbao] mints github (_openbao), so a machine with a github file never
hands a release step a key, and no release step is ever handed the deploy key.

Nothing passes from one step to the next but the forge. The version is the
same in every step because it is worked out the same way: `--version`; else
the release PR `--resume` names; else the Conventional Commits from the newest
vX.Y.Z tag behind this clone's HEAD to HEAD, which a tag made on the release's
own merge commit is never behind, raised to what the pending notes ask: MAJOR
for a Removed entry or one marked BREAKING (R4), MINOR for an Added one.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from sdlc_jobs import _bump, _prs, constitution
from sdlc_jobs._core import (
    FLEET_PUBLIC_KEY,
    ITEM,
    SDLC_PUBLIC_KEY,
    SEMVER,
    CannotRunError,
    Response,
    Tools,
    images,
    parse_includes,
)
from sdlc_jobs._github import APP_LOGIN, Api, ApiError, GitHub, persist
from sdlc_jobs._retry import SPENT, Retry, attempt, transient_text
from sdlc_jobs.life import _hosts, _openbao, _runner
from sdlc_jobs.life._runner import RefusedError, Run, Step, Wait, wait_for

COMMAND = "release"
WORKFLOW = "ci.yml"
BRANCH = "ashigaru/release-"
REPO_ROOT = Path("/repo")
# The one image sdlc's own key signs (scripts/self.sh); every other image is the fleet key's.
SDLC_IMAGE = "quay.io/crunchtools/sdlc"
# A check passes as the Desk's cuts judge it (ashigaru automerge.PASSING).
PASSING = ("success", "skipped", "neutral")
# A label that leaves a release PR to a person (ashigaru automerge.FLAGS).
FLAGS = frozenset({"needs-human"})
_NOT_FOUND = 404
_REFUSED = (405, 409)
_CONFLICT = 409
# origin, and nothing else: github.com/<owner>/<name> over https or ssh.
_ORIGIN = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/(?P<name>[A-Za-z0-9._-]+?)(?:\.git)?/?"
)
_TAG = re.compile(rf"v({SEMVER.pattern})")
# A Conventional Commit subject: type, optional scope, optional `!`, colon.
_SUBJECT = re.compile(r"(?P<type>[A-Za-z]+)(?:\([^)]*\))?(?P<bang>!)?:\s")
_BREAKING = re.compile(r"^BREAKING[ -]CHANGE:", re.MULTILINE)
# A release note that marks itself breaking, as a commit's footer does.
_BREAKING_NOTE = re.compile(r"\bBREAKING\b")
# What a commit asks of the version, least to most.
_PATCH, _FEATURE, _BREAKS = 0, 1, 2
SKOPEO_SECONDS = 120
# How far this machine's clock may run ahead of GitHub's when a run is matched
# to the dispatch that made it.
CLOCK_SKEW = 120
COSIGN_SECONDS = 300
# How a read of the forge or the registry rides out a flaky network (_retry).
# The dispatch is never tried again: a second POST would start a second run.
RETRY = Retry()

# How long each wait gives the forge, and how often it asks. A run's wait to
# finish is how long it may sit before it starts; see RUNNING.
WAITS = {
    "run": (300.0, 10.0),  # the dispatch's run to appear
    "dispatch": (1800.0, 20.0),  # the dispatch's run to start: then the release PR
    "checks": (3600.0, 30.0),  # the release PR's required checks
    "landing": (3600.0, 30.0),  # the push run on the merge commit
}
# How long a run that has started may take in all: a slow check is still a run
# that will end (trentina's takes 35-45 minutes on a dispatch).
RUNNING = 7200.0


# --- what a step reaches the world through; the suite replaces each -----------


def connect(run: Run) -> Api:
    """GitHub as the github credential sees it: the machine's file, or minted by its OpenBao."""
    hosts = _hosts.load()
    if hosts.openbao is not None:
        return GitHub(_openbao.mint(run, hosts, origin_repo()), retry=RETRY)
    return GitHub(run.credential("github"), retry=RETRY)


def git(*args: str) -> str | None:
    """git's stdout in the clone bin/sdlc mounted, or None when git says no."""
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args], capture_output=True, text=True, check=False
    )
    return proc.stdout if proc.returncode == 0 else None


def desk(url: str, token: str) -> tuple[Api, str]:
    """The Desk's API at `url`, and the path it is served under.

    The same REST client GitHub's calls use: one host, https only, and a
    redirect to another host never carries the token.
    """
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.netloc:
        raise CannotRunError(f"the Desk is reached over https only, not {url}")
    return GitHub(token, host=parts.netloc, retry=RETRY), parts.path.rstrip("/")


class FlakyError(CannotRunError):
    """A registry tool failed the way a flaky network fails: worth another try."""


def tool(argv: list[str], seconds: int) -> subprocess.CompletedProcess[str]:
    """`argv`'s answer, tried again while it fails or times out the way a network does.

    Spent, a 2 that says it was the network; any other failure is the caller's to read.
    """

    what = f"{argv[0]} {argv[1]} {argv[-1]}"

    def once() -> subprocess.CompletedProcess[str]:
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, check=False, timeout=seconds
            )
        except subprocess.TimeoutExpired as err:
            raise FlakyError(f"{what}: timed out after {seconds}s") from err
        if proc.returncode != 0 and transient_text(proc.stderr):
            raise FlakyError(f"{what}: {proc.stderr.strip()[:300]}")
        return proc

    try:
        return attempt(once, lambda err: isinstance(err, FlakyError), RETRY)
    except FlakyError as err:
        raise CannotRunError(f"{SPENT.format(tries=RETRY.tries)}: {err}") from err


def digest_of(ref: str) -> str | None:
    """The digest `ref` names in its registry, or None when it names nothing."""
    proc = tool(
        ["skopeo", "inspect", "--no-tags", "--format", "{{.Digest}}", f"docker://{ref}"],
        SKOPEO_SECONDS,
    )
    if proc.returncode == 0:
        return proc.stdout.strip() or None
    if "manifest unknown" in proc.stderr or "not found" in proc.stderr.lower():
        return None
    raise CannotRunError(f"skopeo could not read {ref}: {proc.stderr.strip()[:300]}")


def signed(ref: str, key: str) -> bool:
    """Does `ref` (by digest) carry `key`'s signature, as promote verifies it?

    A verify that could not reach the registry is not an unsigned image: it is
    tried again, and spent it is a 2, never a refusal.
    """
    with tempfile.TemporaryDirectory() as scratch:
        pub = Path(scratch) / "key.pub"
        pub.write_text(key)
        argv = ["cosign", "verify", "--insecure-ignore-tlog", "--key", str(pub), ref]
        proc = tool(argv, COSIGN_SECONDS)
    return proc.returncode == 0


ENV: Mapping[str, str] = os.environ
TIMER: tuple[Callable[[], float], Callable[[float], None]] = (time.monotonic, time.sleep)


def now() -> datetime:
    """This machine's time, in UTC: when a dispatch was made, for matching its run."""
    return datetime.now(UTC)


def today() -> str:
    """The CHANGELOG heading's date, UTC's, as the App's release commit writes it."""
    return datetime.now(UTC).date().isoformat()


# --- what every step works out the same way ------------------------------------


@dataclass
class Asked:
    """The person's arguments, checked."""

    version: str | None
    item: str | None
    includes: list[str]
    resume: str | None


class Forge(Protocol):
    """What the check, review and merge helpers read: GitHub, the repo, its default branch.

    A Release is one; so is `sdlc hotfix`'s pull request, which waits and
    merges the same way.
    """

    api: Api
    repo: str
    default: str


@dataclass
class Release:
    """What every step knows of the release, read back from the forge."""

    api: Api
    repo: str
    default: str
    head: str
    version: str
    asked: Asked

    @property
    def branch(self) -> str:
        return f"{BRANCH}{self.version}"

    @property
    def tag(self) -> str:
        return f"v{self.version}"

    def url(self, path: str = "") -> str:
        return f"https://github.com/{self.repo}{path}"


def origin_repo() -> str:
    """owner/name from origin's URL, parsed strictly, or a 2."""
    url = (git("remote", "get-url", "origin") or "").strip()
    m = _ORIGIN.fullmatch(url)
    if not m:
        raise CannotRunError(f"origin is not github.com/<owner>/<name>: {url or 'no origin'}")
    return f"{m['owner']}/{m['name']}"


def identity(api: Api) -> tuple[str, str]:
    """(owner/name, default branch) of origin, confirmed by GitHub, or a 2."""
    repo = origin_repo()
    try:
        found = api.request("GET", f"/repos/{repo}")
    except ApiError as err:
        raise CannotRunError(f"{repo} does not resolve on GitHub: {err}") from err
    name = (found or {}).get("full_name")
    default = (found or {}).get("default_branch")
    if not isinstance(name, str) or name.lower() != repo.lower() or not isinstance(default, str):
        raise CannotRunError(f"GitHub answers {name!r} for {repo}, not that repo")
    return name, default


def local_head() -> str:
    head = (git("rev-parse", "HEAD") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        raise CannotRunError("this clone has no HEAD commit")
    return head


def triple(version: str) -> tuple[int, int, int]:
    a, b, c = (int(p) for p in version.split("."))
    return a, b, c


def tags(api: Api, repo: str) -> list[str]:
    """Every vX.Y.Z tag's version, newest first."""
    names = [t.get("name") for t in api.pages(f"/repos/{repo}/tags") if isinstance(t, dict)]
    found = [m[1] for n in names if isinstance(n, str) and (m := _TAG.fullmatch(n))]
    return sorted(set(found), key=triple, reverse=True)


def bump(version: str, messages: Sequence[str], level: int = _PATCH) -> str:
    """The next version after `version` for these commit messages (constitution R1).

    A breaking change bumps MAJOR, or MINOR before 1.0.0; a feat bumps MINOR;
    anything else PATCH. `level` is the least the release notes already ask.
    """
    major, minor, patch = triple(version)
    for message in messages:
        m = _SUBJECT.match(message)
        if (m and m["bang"]) or _BREAKING.search(message):
            level = max(level, _BREAKS)
        elif m and m["type"].lower() == "feat":
            level = max(level, _FEATURE)
    if level == _BREAKS and major > 0:
        return f"{major + 1}.0.0"
    if level >= _FEATURE:
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def behind_head(api: Api, repo: str, head: str) -> tuple[str, list[str]] | None:
    """(version, messages since it) for the newest vX.Y.Z tag HEAD has; None when it has none."""
    for version in tags(api, repo):
        compared = api.request("GET", f"/repos/{repo}/compare/v{version}...{head}")
        if (compared or {}).get("status") in ("ahead", "identical"):
            commits = compared.get("commits") or []
            return version, [str((c.get("commit") or {}).get("message", "")) for c in commits]
    return None


def noted(sections: Mapping[str, Sequence[str]]) -> int:
    """What the pending release notes ask of the version (constitution R4).

    A Removed entry, or one marked BREAKING, breaks; an Added entry is a feature.
    """
    if sections.get("Removed") or any(
        _BREAKING_NOTE.search(e) for entries in sections.values() for e in entries
    ):
        return _BREAKS
    return _FEATURE if sections.get("Added") else _PATCH


def notes_at_head() -> dict[str, list[str]]:
    """The entries the release would ship, read from this clone's HEAD."""
    paths = (git("ls-tree", "--name-only", "HEAD", f"{_bump.FRAGMENTS}/") or "").splitlines()
    try:
        return _bump.pending(lambda path: git("show", f"HEAD:{path}"), paths)
    except _bump.ReleaseError as err:
        raise RefusedError(f"the release commit cannot be made: {err}") from err


def r4(changelog: str) -> list[str]:
    """The constitution's R4 findings on `changelog`, by its own check, not a copy of it."""
    report = constitution.Report()
    with tempfile.TemporaryDirectory() as root:
        (Path(root) / _bump._CHANGELOG).write_text(changelog)
        constitution.check_release(Path(root), report)
    return report.findings


def derived(api: Api, repo: str, head: str) -> str:
    since = behind_head(api, repo, head)
    if since is None:
        raise RefusedError(
            f"{repo} has no vX.Y.Z tag behind HEAD to derive a version from; "
            "name one with --version"
        )
    base, messages = since
    if not messages:
        raise RefusedError(f"nothing has landed since v{base}: there is nothing to release")
    return bump(base, messages, noted(notes_at_head()))


def release_pull(api: Api, repo: str, number: int) -> dict[str, Any]:
    """The pull request --resume names, which must be the App's release PR, or a 1."""
    pull = api.request("GET", f"/repos/{repo}/pulls/{number}") or {}
    ref = (pull.get("head") or {}).get("ref", "")
    m = re.fullmatch(rf"{re.escape(BRANCH)}({SEMVER.pattern})", str(ref))
    if not m:
        raise RefusedError(f"{repo}#{number} is not on an {BRANCH}X.Y.Z branch: {ref!r}")
    authored(pull, f"{repo}#{number}")
    if pull.get("state") != "open" and not pull.get("merged_at"):
        raise RefusedError(f"{repo}#{number} was closed unmerged; cut the release again")
    return pull


def authored(pull: Mapping[str, Any], where: str) -> None:
    """A release PR the Ashigaru App did not write, or from another repo, is a 1."""
    login = (pull.get("user") or {}).get("login")
    if login != APP_LOGIN:
        raise RefusedError(f"{where} was opened by {login!r}, not the Ashigaru App ({APP_LOGIN})")


_KNOWN: dict[int, Release] = {}


def release_of(run: Run) -> Release:
    """What this step knows of the release, from origin, GitHub and the arguments.

    Worked out once per run of a step: its `done` and its `run` ask the same.
    """
    if id(run) in _KNOWN:
        return _KNOWN[id(run)]
    asked = asked_of(parser().parse_args(run.argv))
    api = connect(run)
    repo, default = identity(api)
    head = local_head()
    if asked.resume is not None:
        named, number = _runner.parse_ref(asked.resume)
        if named.lower() != repo.lower():
            raise CannotRunError(f"--resume names {named}, and this clone is {repo}")
        pull = release_pull(api, repo, number)
        version = pull["head"]["ref"][len(BRANCH) :]
        if asked.version is not None and asked.version != version:
            raise CannotRunError(
                f"--version {asked.version}, and {asked.resume} releases {version}"
            )
        run.resume_ref = f"{repo}#{number}"
    else:
        version = asked.version or derived(api, repo, head)
    _KNOWN[id(run)] = Release(api, repo, default, head, version, asked)
    return _KNOWN[id(run)]


# --- the forge's answers ------------------------------------------------------


def pulls(rel: Release) -> list[dict[str, Any]]:
    """Every PR from this repo's ashigaru/release-X.Y.Z into the default branch; App-only."""
    owner = rel.repo.split("/", 1)[0]
    found = rel.api.request(
        "GET", f"/repos/{rel.repo}/pulls?head={owner}:{rel.branch}&state=all&per_page=100"
    )
    mine = [
        p
        for p in found or []
        if (p.get("head") or {}).get("ref") == rel.branch
        and ((p.get("head") or {}).get("repo") or {}).get("full_name", "").lower()
        == rel.repo.lower()
        and (p.get("base") or {}).get("ref") == rel.default
    ]
    for p in mine:
        authored(p, f"{rel.repo}#{p.get('number')}")
    return mine


def open_pull(rel: Release) -> dict[str, Any] | None:
    """The one open release PR, or None; two open is a 2."""
    found = [p for p in pulls(rel) if p.get("state") == "open"]
    if len(found) > 1:
        numbers = ", ".join(f"#{p.get('number')}" for p in found)
        raise CannotRunError(
            f"{rel.repo} has {len(found)} open release PRs for {rel.version}: {numbers}"
        )
    return found[0] if found else None


def merged_pull(rel: Release) -> dict[str, Any] | None:
    return next((p for p in pulls(rel) if p.get("merged_at")), None)


def merged(run: Run) -> bool:
    """Has the release PR merged?"""
    rel = release_of(run)
    return any(p.get("merged_at") for p in pulls(rel))


def tagged(rel: Release) -> str | None:
    """The commit the vX.Y.Z tag names, or None when there is no such tag."""
    try:
        ref = rel.api.request("GET", f"/repos/{rel.repo}/git/ref/tags/{rel.tag}")
    except ApiError as err:
        if err.status == _NOT_FOUND:
            return None
        raise
    obj = (ref or {}).get("object") or {}
    if obj.get("type") == "tag":  # annotated: the tag object names the commit
        obj = (rel.api.request("GET", f"/repos/{rel.repo}/git/tags/{obj.get('sha')}") or {}).get(
            "object"
        ) or {}
    return str(obj.get("sha", "")) or None


def existing(rel: Release) -> str | None:
    """What says this release was already cut: its open or merged PR, or its tag; else None.

    A PR closed unmerged is a cut that was abandoned, so it is cut again.
    """
    live = [p for p in pulls(rel) if p.get("state") == "open" or p.get("merged_at")]
    if live:
        return f"{rel.repo}#{live[0].get('number')}"
    return rel.tag if tagged(rel) is not None else None


def resuming(run: Run) -> bool:
    """Is this run carrying on with the release PR --resume names?

    Only that skips preflight, lease and dispatch: a release this run did not
    name is refused by preflight, never adopted as this one.
    """
    return release_of(run).asked.resume is not None


# A required check: its name, and the App that must report it (None: any).
Need = tuple[str, int | None]


def required(rel: Forge) -> set[Need]:
    """The checks the default branch requires, by ruleset or classic protection, with their Apps."""
    branch = urllib.parse.quote(rel.default, safe="")
    needs: set[Need] = set()
    for rule in rel.api.pages(f"/repos/{rel.repo}/rules/branches/{branch}"):
        if isinstance(rule, dict) and rule.get("type") == "required_status_checks":
            for need in (rule.get("parameters") or {}).get("required_status_checks") or []:
                if isinstance(need, dict) and isinstance(need.get("context"), str):
                    app = need.get("integration_id")
                    needs.add((need["context"], app if isinstance(app, int) else None))
    found = rel.api.request("GET", f"/repos/{rel.repo}/branches/{branch}") or {}
    classic = (found.get("protection") or {}).get("required_status_checks") or {}
    for check in classic.get("checks") or []:
        if isinstance(check, dict) and isinstance(check.get("context"), str):
            app = check.get("app_id")
            needs.add((check["context"], app if isinstance(app, int) else None))
    known = {name for name, _ in needs}
    needs.update((c, None) for c in classic.get("contexts") or [] if c not in known)
    return needs


def reported(rel: Forge, sha: str) -> list[tuple[str, int | None, str]]:
    """(name, App, verdict) for each check run and commit status on `sha`; "pending" until done."""
    seen: list[tuple[str, int | None, str]] = []
    runs = rel.api.pages(f"/repos/{rel.repo}/commits/{sha}/check-runs?filter=latest", "check_runs")
    for cr in runs:
        state = cr.get("conclusion") if cr.get("status") == "completed" else "pending"
        app = (cr.get("app") or {}).get("id")
        seen.append(
            (str(cr.get("name")), app if isinstance(app, int) else None, str(state or "pending"))
        )
    status = rel.api.request("GET", f"/repos/{rel.repo}/commits/{sha}/status") or {}
    for st in status.get("statuses") or []:
        state = st.get("state")
        verdict = (
            "success" if state == "success" else "pending" if state == "pending" else "failure"
        )
        seen.append((str(st.get("context")), None, verdict))
    return seen


def verdict(need: Need, seen: list[tuple[str, int | None, str]]) -> str:
    """One requirement's verdict: what its App reported under its name, combined as the Desk does.

    Never reported is pending; any pending is pending; else any failure fails.
    """
    name, app = need
    states = [v for n, a, v in seen if n == name and (app is None or a == app)]
    if not states or "pending" in states:
        return "pending"
    return next((v for v in states if v not in PASSING), states[0])


def judged(rel: Forge, pull: Mapping[str, Any], what: str = "the release PR") -> bool | None:
    """True when every required check passed on the PR's head; None while any is pending.

    A required check that failed is a 1 naming it.
    """
    need = required(rel)
    if not need:
        raise RefusedError(
            f"{rel.default} requires no checks, and nothing is merged that nothing judged"
        )
    seen = reported(rel, pull["head"]["sha"])
    states = {n: verdict(n, seen) for n in need}
    failed = sorted(n[0] for n, v in states.items() if v not in (*PASSING, "pending"))
    if failed:
        raise RefusedError(
            f"required checks failed on {what}: "
            + ", ".join(failed)
            + f"\n{pull.get('html_url', '')}"
        )
    return True if all(v in PASSING for v in states.values()) else None


def runs(rel: Release, event: str, sha: str) -> list[dict[str, Any]]:
    return (
        rel.api.request(
            "GET",
            f"/repos/{rel.repo}/actions/workflows/{WORKFLOW}/runs"
            f"?event={event}&head_sha={sha}&per_page=100",
        ).get("workflow_runs")
        or []
    )


def finished(rel: Release, run_id: int, what: str) -> None:
    """Wait for run `run_id` to complete; anything but success is a 1 naming the failed jobs.

    WAITS[what] bounds only the time before the run is seen in progress; once
    it is, it has RUNNING in all. Each limit is a 2 that says which it was.
    """
    path = f"/repos/{rel.repo}/actions/runs/{run_id}"
    url = rel.url(f"/actions/runs/{run_id}")
    timeout, every = WAITS[what]
    clock = TIMER[0]
    began = clock()
    started = False

    def probe() -> dict[str, Any] | None:
        nonlocal started
        got = rel.api.request("GET", path) or {}
        status = got.get("status")
        if status == "completed":
            return got
        started = started or status == "in_progress"
        if not started and clock() - began >= timeout:
            raise _runner.WaitExpiredError(
                f"waited {timeout:.0f}s for the {what} run to start, "
                f"and it stayed {status or 'unreported'}\n{url}"
            )
        return None

    running = Wait(f"the {what} run to finish while it was in progress", url, RUNNING, every)
    done = wait_for(probe, running, TIMER)
    if done.get("conclusion") != "success":
        jobs = rel.api.pages(f"{path}/jobs", "jobs")
        bad = [
            f"{j.get('name')} ({j.get('conclusion')})"
            for j in jobs
            if j.get("conclusion") not in PASSING
        ]
        raise RefusedError(
            f"the {what} run ended {done.get('conclusion')}: "
            f"{', '.join(bad) or 'no job failed'}\n{url}"
        )


def the_run(run: Run, rel: Release, which: tuple[str, str, set[object], str], what: str) -> None:
    """Wait for the one new run, then for it to pass.

    `which` is (event, sha, before, after): a run of ci.yml for `event` on
    `sha`, not among the ids `before`, created no earlier than `after` (UTC,
    ISO 8601; "" for any). A run on another ref, such as the tag push of the
    release's own vX.Y.Z on the same commit, or one that skipped every job,
    publishes nothing and is not it. Two that could still be it is a 2:
    nothing says which one is this release's.
    """
    event, sha, before, after = which

    def ours(r: dict[str, Any]) -> bool:
        return r.get("head_branch") in (None, rel.default) and r.get("conclusion") != "skipped"

    def probe() -> dict[str, Any] | None:
        new = [
            r
            for r in runs(rel, event, sha)
            if r.get("id") not in before
            and r.get("event") == event
            and r.get("head_sha") == sha
            and str(r.get("path", WORKFLOW)).endswith(WORKFLOW)
            and str(r.get("created_at", "")) >= after
            and ours(r)
        ]
        if len(new) > 1:
            urls = ", ".join(str(r.get("html_url", r.get("id"))) for r in new)
            raise CannotRunError(f"{len(new)} runs could be the {what} run: {urls}")
        return new[0] if new else None

    timeout, every = WAITS["run"]
    url = rel.url(f"/actions/workflows/{WORKFLOW}")
    found = wait_for(probe, Wait(f"the {what} run", url, timeout, every), TIMER)
    run.say(f"{what} run: {found.get('html_url', found.get('id'))}")
    finished(rel, int(found["id"]), what)


# --- the steps ------------------------------------------------------------------


def step_identify(run: Run) -> None:
    if ENV.get("JOSUI_NAME") and asked_of(parser().parse_args(run.argv)).item is None:
        raise RefusedError(
            "an agent releases under a work item: pass --item aN (JOSUI_NAME is set)"
        )
    rel = release_of(run)
    run.say(f"{rel.repo} {rel.version}, from {rel.default} at {rel.head[:12]}")


def step_preflight(run: Run) -> None:
    rel = release_of(run)
    there = existing(rel)
    if there is not None:
        resume = f"; carry it on with --resume {there}" if "#" in there else ""
        raise RefusedError(f"{rel.repo} {rel.version} was already cut: {there}{resume}")
    branch = (git("symbolic-ref", "--quiet", "--short", "HEAD") or "").strip()
    if branch != rel.default:
        raise RefusedError(
            f"a release is cut from {rel.default}, and this clone is on {branch or 'no branch'}"
        )
    quoted = urllib.parse.quote(rel.default, safe="")
    there = (
        (rel.api.request("GET", f"/repos/{rel.repo}/branches/{quoted}") or {}).get("commit") or {}
    ).get("sha")
    if there != rel.head:
        raise RefusedError(
            f"this clone's {rel.default} is at {rel.head[:12]} and origin's at {str(there)[:12]}: "
            f"git pull, then release"
        )
    newest = tags(rel.api, rel.repo)
    if newest and triple(rel.version) <= triple(newest[0]):
        raise RefusedError(f"{rel.version} is not newer than the newest tag, v{newest[0]}")

    def read(path: str) -> str | None:
        return git("show", f"HEAD:{path}")

    paths = (git("ls-tree", "--name-only", "HEAD", f"{_bump.FRAGMENTS}/") or "").splitlines()
    try:
        edits = _bump.release_edits(read, rel.version, today(), paths)
    except _bump.ReleaseError as err:
        raise RefusedError(f"the release commit cannot be made: {err}") from err
    log = read(_bump._CHANGELOG) or ""
    findings = r4(edits.get(_bump._CHANGELOG) or log)
    if findings:
        before = _bump.released(log)
        asks = noted(_bump.pending(read, paths))
        breaking = bump(before, [], _BREAKS) if before and asks == _BREAKS else None
        passes = (
            f"; release {breaking} instead (--version {breaking})"
            if breaking and triple(rel.version) < triple(breaking)
            else ""
        )
        raise RefusedError(f"the constitution refuses {rel.version}: {'; '.join(findings)}{passes}")
    run.say(f"{rel.version} moves {', '.join(sorted(edits)) or 'nothing'}")


def step_lease(run: Run) -> None:
    rel = release_of(run)
    hosts = _hosts.load()
    if hosts.desk_url is None:
        run.say("UNLEASED: the Desk will adopt this release")
        return
    api, base = desk(hosts.desk_url, run.credential("desk"))
    body: dict[str, object] = {"repo": rel.repo, "version": rel.version}
    if rel.asked.item is not None:
        body["item"] = rel.asked.item
    path = f"{base}/v1/releases"
    try:
        # Safe to repeat: a lease the lost answer did take is a 409 that `ours` reads.
        persist(lambda: api.request("POST", path, body), "POST", path, RETRY)
    except ApiError as err:
        if err.status != _CONFLICT:
            raise CannotRunError(
                f"the Desk would not lease {rel.repo} {rel.version}: {err}"
            ) from err
        if not ours(rel, api, base):
            raise RefusedError(f"the Desk holds another release's lease: {err}") from err
        run.say(f"the Desk's lease on {rel.repo} is already this release's")
        return
    run.say(f"leased {rel.repo} {rel.version} on the Desk")


def ours(rel: Release, api: Api, base: str) -> bool:
    """Is the lease in flight on this repo for this version and item?"""
    leases = api.request("GET", f"{base}/v1/releases")
    if not isinstance(leases, list):
        raise CannotRunError(f"the Desk's {base}/v1/releases is not a list of leases")
    return any(
        isinstance(lease, dict)
        and str(lease.get("repo", "")).lower() == rel.repo.lower()
        and lease.get("version") == rel.version
        and lease.get("item") == rel.asked.item
        and not lease.get("ended_at")
        for lease in leases
    )


def step_dispatch(run: Run) -> None:
    rel = release_of(run)
    before = {r.get("id") for r in runs(rel, "workflow_dispatch", rel.head)}
    after = (now() - timedelta(seconds=CLOCK_SKEW)).strftime("%Y-%m-%dT%H:%M:%SZ")
    inputs = {"version": rel.version}
    if rel.asked.item is not None:
        inputs["item"] = rel.asked.item
    if rel.asked.includes:
        inputs["includes"] = ",".join(rel.asked.includes)
    rel.api.request(
        "POST",
        f"/repos/{rel.repo}/actions/workflows/{WORKFLOW}/dispatches",
        {"ref": rel.default, "inputs": inputs},
    )
    the_run(run, rel, ("workflow_dispatch", rel.head, before, after), "dispatch")


def step_pr(run: Run) -> None:
    rel = release_of(run)
    pull = open_pull(rel)
    if pull is None:
        raise RefusedError(
            f"the dispatch finished and {rel.repo} has no open release PR on {rel.branch}"
        )
    run.resume_ref = f"{rel.repo}#{pull['number']}"
    run.say(f"release PR: {pull.get('html_url', run.resume_ref)}")
    flagged(rel, pull)
    the_apps_cut(rel, pull["head"]["sha"])
    green(rel, pull)
    run.say(f"every required check passed on {pull['head']['sha'][:12]}")


def green(rel: Release, pull: Mapping[str, Any]) -> None:
    """Wait for every required check on the PR's head to pass; a failure is a 1."""
    timeout, every = WAITS["checks"]
    wait = Wait("the release PR's required checks", str(pull.get("html_url", "")), timeout, every)
    wait_for(lambda: judged(rel, pull), wait, TIMER)


def step_merged(run: Run) -> None:
    rel = release_of(run)
    pull = open_pull(rel)
    if pull is None:
        raise RefusedError(f"{rel.repo} has no open release PR on {rel.branch} to merge")
    run.resume_ref = f"{rel.repo}#{pull['number']}"
    head = pull["head"]["sha"]
    # This step's own read of the head: the merge is pinned to the head it judged.
    flagged(rel, pull)
    the_apps_cut(rel, head)
    green(rel, pull)
    moved(rel, head)
    path = f"/repos/{rel.repo}/pulls/{pull['number']}/merge"
    try:
        # Safe to repeat: pinned to `head`, and a merge the lost answer did make is a 405.
        persist(
            lambda: rel.api.request("PUT", path, {"merge_method": "squash", "sha": head}),
            "PUT",
            path,
            RETRY,
        )
    except ApiError as err:
        # 405 is also what a PR another merger (the Desk's cut) already merged answers.
        if err.status not in _REFUSED:
            raise
        if not (rel.api.request("GET", f"/repos/{rel.repo}/pulls/{pull['number']}") or {}).get(
            "merged_at"
        ):
            raise RefusedError(
                f"GitHub would not merge {run.resume_ref} at {head[:12]}: {err}"
            ) from err
        run.say(f"{run.resume_ref} was already merged")
    as_passed(rel, pull["number"], head)
    run.say(f"merged {run.resume_ref} at {head[:12]}")


def flagged(rel: Forge, pull: Mapping[str, Any]) -> None:
    """The Desk's cut refusals (ashigaru desk/cuts.py `refusal`): a draft, a flag, changes asked."""
    where = f"{rel.repo}#{pull['number']}"
    if pull.get("draft"):
        raise RefusedError(f"{where} is a draft")
    labels = {
        str(label.get("name")) for label in pull.get("labels") or [] if isinstance(label, dict)
    }
    if FLAGS & labels:
        raise RefusedError(f"{where} is flagged {', '.join(sorted(FLAGS & labels))}")
    latest: dict[str, str] = {}
    for review in rel.api.pages(f"/repos/{rel.repo}/pulls/{pull['number']}/reviews"):
        login, state = (review.get("user") or {}).get("login"), review.get("state")
        if isinstance(login, str) and state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[login] = str(state)
    asked = sorted(who for who, state in latest.items() if state == "CHANGES_REQUESTED")
    if asked:
        raise RefusedError(f"{where} has changes requested by {', '.join(asked)}")


class ForgeTools(Tools):
    """`Tools`' GitHub calls answered by an `Api`, so `_prs` judges a tree here as in CI."""

    def __init__(self, api: Api) -> None:
        self.api = api

    def http(
        self, method: str, url: str, headers: Mapping[str, str], payload: bytes | None = None
    ) -> Response:
        """`url`'s path on the Api: its answer as a 200 with JSON, an ApiError as its status.

        `headers` are dropped, because the Api carries its own credential and media type.
        """
        del headers
        path = url.removeprefix("https://api.github.com")
        try:
            got = self.api.request(method, path, None if payload is None else json.loads(payload))
        except ApiError as err:
            return Response(err.status, str(err).encode())
        return Response(200, json.dumps(got).encode())


# GitHub commits what an App writes through the API as web-flow, signed with its own key.
WEB_FLOW = "web-flow"


def the_apps_cut(rel: Release, head: str) -> None:
    """A 1 unless `head` is the App's one release commit, exactly `release_edits` on its parent.

    The App authors it; GitHub commits it as the App or, through the API, as
    web-flow, and either way its signature is valid.

    The same tree equality phase 0 trusts in CI (`_prs.release_of`): a commit
    pushed onto the release branch after the cut, or a hand-made branch, is
    not what the App cut and is merged by hand or not at all.
    """
    commit = rel.api.request("GET", f"/repos/{rel.repo}/commits/{head}") or {}
    author = str((commit.get("author") or {}).get("login"))
    committer = str((commit.get("committer") or {}).get("login"))
    if author != APP_LOGIN or committer not in (APP_LOGIN, WEB_FLOW):
        raise RefusedError(
            f"the release PR's head {head[:12]} is by {author}, {committer}, not the App alone"
        )
    # GitHub marks a signature valid only when it is the committer's own key, so a
    # valid one with the committer checked above was signed by the App or by web-flow.
    seal = (commit.get("commit") or {}).get("verification") or {}
    if seal.get("verified") is not True or seal.get("reason") != "valid":
        raise RefusedError(
            f"the release PR's head {head[:12]} has no valid signature "
            f"({seal.get('reason') or 'unsigned'}), so it is not provably the App's"
        )
    # _prs prints its own "gates:" line saying why; it stays on the output as it is.
    parent = _prs.release_of(ForgeTools(rel.api), {}, rel.repo, head, rel.version)
    if parent is None:
        raise RefusedError(
            f"the release PR is not exactly the App's cut of {rel.version}; the line above says why"
        )
    # Who made the commit is only as good as its email; what it holds is not. The
    # cut must sit on reviewed code, so its parent is on the default branch already.
    on = rel.api.request("GET", f"/repos/{rel.repo}/compare/{rel.default}...{parent}") or {}
    if on.get("status") not in ("identical", "behind"):
        raise RefusedError(
            f"the release PR's cut sits on {parent[:12]}, which is not on {rel.default}"
        )


def as_passed(rel: Forge, number: int, head: str) -> None:
    """A 1 unless the merge commit's tree is the head's that passed: nothing else came with it.

    The base can move between the last look and the merge; a squash over a base
    the head does not hold makes a tree the checks never judged, and this says so.
    """
    pull = rel.api.request("GET", f"/repos/{rel.repo}/pulls/{number}") or {}
    commit = str(pull.get("merge_commit_sha") or "")
    if not pull.get("merged_at") or not commit:
        raise RefusedError(f"{rel.repo}#{number} is not merged")
    merged_tree = (rel.api.request("GET", f"/repos/{rel.repo}/git/commits/{commit}") or {}).get(
        "tree"
    )
    head_tree = (rel.api.request("GET", f"/repos/{rel.repo}/git/commits/{head}") or {}).get("tree")
    if (merged_tree or {}).get("sha") != (head_tree or {}).get("sha"):
        raise RefusedError(
            f"{rel.repo}#{number} merged as {commit[:12]}, whose tree is not the one whose checks "
            f"passed on {head[:12]}: {rel.default} moved under the merge. Do not ship it unread."
        )


def moved(rel: Release, head: str) -> None:
    """A 1 when the default branch gained commits the release PR does not hold.

    They merged after the cut: merging the release on top would put their
    CHANGELOG entries under a section that is about to be frozen, and ship
    them as a release nobody cut.
    """
    compared = rel.api.request("GET", f"/repos/{rel.repo}/compare/{rel.default}...{head}") or {}
    if compared.get("status") in ("ahead", "identical"):
        return
    since = rel.api.request("GET", f"/repos/{rel.repo}/compare/{head}...{rel.default}") or {}
    subjects = [
        str((c.get("commit") or {}).get("message", "")).splitlines()[0]
        for c in since.get("commits") or []
    ]
    raise RefusedError(
        f"{rel.default} moved after the release was cut, and the release PR does not hold: "
        + "; ".join(subjects or ["(commits GitHub did not list)"])
        + f"\nclose the release PR and cut {rel.version} again"
    )


def step_image(run: Run) -> None:
    rel = release_of(run)
    pull = merged_pull(rel)
    if pull is None:
        raise RefusedError(f"{rel.repo} has no merged release PR on {rel.branch}")
    run.resume_ref = f"{rel.repo}#{pull['number']}"
    commit = str(pull.get("merge_commit_sha") or "")
    as_passed(rel, pull["number"], pull["head"]["sha"])
    the_run(run, rel, ("push", commit, set(), ""), "landing")
    named = tagged(rel)
    if named != commit:
        raise RefusedError(
            f"{rel.tag} names {named or 'nothing'}, not the merge commit {commit[:12]}"
        )
    try:
        rel.api.request("GET", f"/repos/{rel.repo}/releases/tags/{rel.tag}")
    except ApiError as err:
        if err.status == _NOT_FOUND:
            raise RefusedError(f"{rel.repo} has no GitHub Release for {rel.tag}") from err
        raise
    digest = None
    for image in images(REPO_ROOT, rel.repo):
        landed = published(image.ref, rel.version)
        digest = digest or landed
        run.say(f"{image.ref}:{rel.version} and latest are {landed}, signed")
    run.result = {
        "repo": rel.repo,
        "version": rel.version,
        "commit": commit,
        "digest": digest,
        "release_pr": run.resume_ref,
    }


def published(ref: str, version: str) -> str:
    """The one signed digest `ref`'s X.Y.Z and latest both name, or a 1."""
    exact, latest = digest_of(f"{ref}:{version}"), digest_of(f"{ref}:latest")
    if exact is None:
        raise RefusedError(f"{ref}:{version} was never pushed")
    if latest != exact:
        raise RefusedError(f"{ref}:latest is {latest}, not {version}'s {exact}")
    key, whose = (
        (SDLC_PUBLIC_KEY, "sdlc's key")
        if ref == SDLC_IMAGE
        else (FLEET_PUBLIC_KEY, "the fleet key")
    )
    if not signed(f"{ref}@{exact}", key):
        raise RefusedError(f"{ref}@{exact} does not verify against {whose}")
    return exact


STEPS = [
    Step("identify", step_identify, needs=("github", "openbao")),
    Step("preflight", step_preflight, done=resuming, needs=("github", "openbao")),
    Step("lease", step_lease, done=resuming, needs=("github", "desk", "openbao")),
    Step("dispatch", step_dispatch, done=resuming, needs=("github", "openbao")),
    Step("pr", step_pr, done=merged, needs=("github", "openbao")),
    Step("merged", step_merged, done=merged, needs=("github", "openbao")),
    Step("image", step_image, needs=("github", "openbao")),
]


def parser() -> argparse.ArgumentParser:
    p = _runner.parser(COMMAND, STEPS)
    p.add_argument(
        "--version",
        help="X.Y.Z (default: derived from the Conventional Commits and the pending notes)",
    )
    p.add_argument("--item", help="the work item this release is filed under, aN")
    p.add_argument("--includes", default="", help="the work items it ships, aX,aY")
    return p


def asked_of(args: argparse.Namespace) -> Asked:
    if args.version is not None and not SEMVER.fullmatch(args.version):
        raise CannotRunError(f"--version wants X.Y.Z, not {args.version!r}")
    if args.item is not None and not ITEM.fullmatch(args.item):
        raise CannotRunError(f"--item wants aN, not {args.item!r}")
    includes = parse_includes(args.includes)
    if includes is None:
        raise CannotRunError(f"--includes wants aX,aY, not {args.includes!r}")
    return Asked(args.version, args.item, includes, args.resume)


def main(argv: Sequence[str]) -> int:
    args = parser().parse_args(list(argv))
    asked_of(args)  # a bad argument is a 2 before any step plans or runs
    return _runner.main(COMMAND, list(argv), STEPS, args)
