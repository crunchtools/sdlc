"""A `promote_tag` dispatch: publish the image a release tag never got (#307).

`write` tags and `promote` promotes only on a release pull request's merge, so a
version can be tagged with no image: a repo whose first commit already carried
its version (crunchtools/stackrox v5.0.0, whose versions are upstream's, so no
later one can stand in), or a release whose image job failed. A dispatch of the
default branch's ci.yml with `promote_tag: vX.Y.Z` builds that tag's commit and
promotes it as X.Y.Z, through the same jobs and trust levels a release takes:
check gates the tree, image builds it once, boot gates the digest, and only
promote holds the cosign key.

Each of those jobs calls `pinned` first. It resolves the tag to its commit and
hands the job an environment whose GITHUB_SHA is that commit, so every job
fetches, builds, labels and checks the tagged tree and none of them is told the
default branch's head. `check` puts {"version", "sha"} in its plan as
`promote_tag`; every later job resolves the tag itself and refuses when the
plan's commit is not the one it found, so a tag moved mid-run builds nothing
check did not gate. The workflow stays the default branch's, which is what the
image's build labels and its provenance name.

Refused (check's verdict 1, or promote's 2) when:
- the tag's tree does not carry the version: its CHANGELOG's newest `## [X.Y.Z]`,
  and the version the tree states (pyproject.toml, a hatch file or package.json)
  when it states one, must both be X.Y.Z; promote also refuses an image whose
  version label is not X.Y.Z, since a repo like stackrox states it only there;
- an image is already promoted as X.Y.Z: image asks the registry before it
  builds, and promote never moves a version tag to another digest;
- no one trusted made the tag (`untrusted`).

A scheduled run (the weekly rebuild, the parent poll) takes the same path without a
dispatch (S4, a2539): when no release tag names the default branch's head, which a
fleet-wide CI-file change leaves past the last release, `scheduled` names the newest
release tag, check plans it as `rebuild` once `untrusted` finds the App or a
maintainer made it, and image and promote pin to it through `rebuilt`, refusing when
the tag no longer names the commit check planned; promote asks `untrusted` again. boot has
no plan, so it asks `scheduled` itself. The image carries the tag's version and
promote moves that version and `latest` as a rebuild of the release's own commit:
unreleased content is never what a schedule publishes.
"""

from __future__ import annotations

import re
import urllib.parse
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from sdlc_jobs import _bump
from sdlc_jobs._core import SEMVER, Response, Tools, call, cannot, plan
from sdlc_jobs._github import APP_LOGIN

INPUT = "promote_tag"  # the dispatch input, and the plan's key
REBUILD = "rebuild"  # the plan's key for a scheduled rebuild of the newest release tag
TAG = re.compile(r"v((?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*))")
COMMIT = re.compile(r"[0-9a-f]{40}")
HEADING = re.compile(r"^## \[([^\]]+)\]", re.MULTILINE)
# The roles that may vouch for a tag besides the App: the ones that can change the
# repo's rules. `write` is not one: it is what a tag ruleset exists to keep out.
TRUSTED_ROLES = ("admin", "maintain")
OK = 200
NOT_FOUND = 404
PER_PAGE = 100
TAG_PAGES = 50  # 5,000 tags: more than any fleet repo will have


def requested(event_name: str, event: Mapping[str, Any]) -> str | None:
    """The `promote_tag` a dispatch names, or None: no such dispatch."""
    if event_name != "workflow_dispatch":
        return None
    raw = str((event.get("inputs") or {}).get(INPUT) or "").strip()
    return raw or None


def version_of(tag: str) -> str:
    """X.Y.Z from vX.Y.Z; anything else is a 2."""
    m = TAG.fullmatch(tag)
    if not m:
        cannot(f"{INPUT} is not vX.Y.Z: {tag!r}")
    return m[1]


def pinned(
    event_name: str,
    event: Mapping[str, Any],
    env: Mapping[str, str],
    tools: Tools,
    *,
    planned: bool,
) -> Mapping[str, str]:
    """`env` with GITHUB_SHA the tag's commit for a `promote_tag` dispatch; else `env`.

    `planned` is every job after check: its SDLC_CHECK must carry the same tag at
    the same commit. The dispatch's own head stays readable as SDLC_DISPATCH_SHA.
    """
    tag = requested(event_name, event)
    if tag is None:
        return env
    version = dispatched(event, env, tag)
    sha = tag_commit(tools, env, env.get("GITHUB_REPOSITORY", ""), tag)
    said = plan(env).get(INPUT) if planned else {"version": version, "sha": sha}
    said = said if isinstance(said, dict) else {}
    for ok, why in (
        (said.get("version") == version, f"check's plan does not name {INPUT} {tag}"),
        (said.get("sha") == sha, f"{tag} is {sha} now, not the {said.get('sha')!r} check gated"),
    ):
        if not ok:
            cannot(f"{why}: refused")
    return at(env, INPUT, tag, sha, "SDLC_DISPATCH_SHA")


def at(env: Mapping[str, str], why: str, tag: str, sha: str, head: str) -> Mapping[str, str]:
    """`env` with GITHUB_SHA `tag`'s commit `sha`, the run's own head kept as `head`."""
    print(f"{why}: {tag} is {sha}; this job's commit is that one", flush=True)
    return {**env, "GITHUB_SHA": sha, head: env.get("GITHUB_SHA", "")}


def scheduled(tools: Tools, env: Mapping[str, str]) -> dict[str, str] | None:
    """{"version", "sha"} of the newest release tag, which a scheduled run rebuilds in
    place of its head; None when a release tag names the head, or there is none."""
    repo, head = env.get("GITHUB_REPOSITORY", ""), env.get("GITHUB_SHA", "")
    best: tuple[tuple[int, ...], str, object] | None = None
    for page in range(1, TAG_PAGES + 1):
        resp = get(tools, env, f"/repos/{repo}/tags?per_page={PER_PAGE}&page={page}")
        tags = resp.json() if resp.status == OK else None
        if not isinstance(tags, list):
            cannot(f"the tags of {repo} cannot be listed: {resp.status}")
        for one in tags:
            name = str(one.get("name") or "") if isinstance(one, dict) else ""
            if not (m := TAG.fullmatch(name)):
                continue
            sha = (one.get("commit") or {}).get("sha")
            if sha == head:
                print(f"rebuild: {name} names this commit; it is the release rebuilt")
                return None
            key = tuple(int(p) for p in m[1].split("."))
            if best is None or key > best[0]:
                best = (key, m[1], sha)
        if len(tags) < PER_PAGE:
            break
    else:
        cannot(f"{repo} has more than {TAG_PAGES * PER_PAGE} tags to find the newest in")
    if best is None:
        print("rebuild: no release tag yet; nothing a schedule may publish")
        return None
    _, version, sha = best
    if not isinstance(sha, str) or not COMMIT.fullmatch(sha):
        cannot(f"v{version} does not name a commit: {sha!r}")
    print(f"rebuild: the head is past the last release; v{version} ({sha}) is rebuilt")
    return {"version": version, "sha": sha}


def rebuilt(
    event_name: str, env: Mapping[str, str], tools: Tools, said: object
) -> Mapping[str, str]:
    """`env` with GITHUB_SHA the release tag's commit a scheduled rebuild names; else `env`.

    `said` is the plan's `rebuild` (or, for boot, `scheduled`'s answer): None when the
    head itself is the release. The tag is resolved again, and must still name the
    commit `said` does. The schedule's own head stays readable as SDLC_SCHEDULED_SHA.
    """
    if event_name != "schedule" or said is None:
        return env
    planned = said if isinstance(said, dict) else {}
    tag = f"v{planned.get('version')}"
    if not TAG.fullmatch(tag):
        cannot(f"the plan's {REBUILD} is not a release version: {said!r}")
    sha = tag_commit(tools, env, env.get("GITHUB_REPOSITORY", ""), tag)
    if planned.get("sha") != sha:
        cannot(f"{tag} is {sha} now, not the {planned.get('sha')!r} check planned: refused")
    return at(env, REBUILD, tag, sha, "SDLC_SCHEDULED_SHA")


def dispatched(event: Mapping[str, Any], env: Mapping[str, str], tag: str) -> str:
    """The version a well-formed `promote_tag` dispatch names; any other dispatch is a 2.

    It is a dispatch of the default branch's workflow, and never also a `version`
    dispatch: one run publishes a tag or opens a release, not both.
    """
    version = version_of(tag)
    if str((event.get("inputs") or {}).get("version") or "").strip():
        cannot(f"{INPUT} and version are two dispatches: a tag is published, or a release opened")
    default = (event.get("repository") or {}).get("default_branch", "")
    if not default or env.get("GITHUB_REF") != f"refs/heads/{default}":
        cannot(f"{INPUT} runs the default branch's workflow, not {env.get('GITHUB_REF')!r}")
    return version


def get(tools: Tools, env: Mapping[str, str], path: str) -> Response:
    """One GET; a 404 is an answer, anything but 200 or 404 is a 2."""
    resp = call(tools, env, "GET", path)
    if resp.status not in (OK, NOT_FOUND):
        cannot(f"GET {path} answered {resp.status}: {resp.body[:300]!r}")
    return resp


def ref_object(tools: Tools, env: Mapping[str, str], repo: str, tag: str) -> dict:
    """The object refs/tags/<tag> names ({"type", "sha"}); a missing tag is a 2."""
    resp = get(tools, env, f"/repos/{repo}/git/ref/tags/{tag}")
    doc = resp.json() if resp.status == OK else None
    obj = doc.get("object") if isinstance(doc, dict) else None
    if resp.status == NOT_FOUND or not isinstance(obj, dict):
        cannot(f"{repo} has no tag {tag}")
    return obj


def tag_commit(tools: Tools, env: Mapping[str, str], repo: str, tag: str) -> str:
    """The commit `tag` names, through an annotated tag's object when it is one."""
    obj = ref_object(tools, env, repo, tag)
    if obj.get("type") == "tag":
        doc = get(tools, env, f"/repos/{repo}/git/tags/{obj.get('sha')}").json()
        obj = (doc.get("object") if isinstance(doc, dict) else None) or {}
    sha = obj.get("sha") if obj.get("type") == "commit" else None
    if not isinstance(sha, str) or not COMMIT.fullmatch(sha):
        cannot(f"{tag} does not name a commit: {obj!r}")
    return sha


def tree_refusals(read: Callable[[str], str | None], version: str) -> list[str]:
    """Each way the tagged tree fails to carry `version`, one sentence each."""
    found = []
    released = next(
        (h for h in HEADING.findall(read("CHANGELOG.md") or "") if h.lower() != "unreleased"),
        None,
    )
    if released != version:
        found.append(f"CHANGELOG.md's newest release is {released!r}, not {version}")
    try:
        where, stated = _bump.stated_version(read)
    except _bump.NoVersionError:
        return found  # the image's version label is promote's to check
    except _bump.ReleaseError as err:
        return [*found, str(err)]
    if stated != version:
        found.append(f"{where} states {stated!r}, not {version}")
    return found


def untrusted(tools: Tools, env: Mapping[str, str], repo: str, tag: str) -> str | None:
    """Why `tag` is not one the App or a maintainer made; None when it is.

    Git records no pusher, so the tag's maker is read from GitHub's own records:
    the repository activity that last set refs/tags/<tag> to the object it names
    now (a push), and the GitHub Release published for it (a tag made by creating
    a Release, which the activity log never shows, as stackrox's v5.0.0 was).
    Each that names someone must name the App or an admin or maintainer of the
    repo, and at least one must name someone: no record at all is a refusal.
    """
    current = ref_object(tools, env, repo, tag).get("sha")
    makers: list[tuple[str, str]] = []
    ref = urllib.parse.quote(f"refs/tags/{tag}", safe="")
    resp = get(tools, env, f"/repos/{repo}/activity?ref={ref}&per_page={PER_PAGE}")
    events = resp.json() if resp.status == OK else []
    for one in events if isinstance(events, list) else []:
        if isinstance(one, dict) and one.get("after") == current:
            makers.append(("the push that set it", login_of(one.get("actor"))))
            break  # newest first: the push that set what the tag names now
    resp = get(tools, env, f"/repos/{repo}/releases/tags/{tag}")
    if resp.status == OK:
        doc = resp.json()
        makers.append(
            ("its Release", login_of(doc.get("author") if isinstance(doc, dict) else None))
        )
    if not makers:
        return f"nothing records who made {tag}: no push of it in the activity log, no Release"
    for what, login in makers:
        if not trusted(tools, env, repo, login):
            return f"{what} was made by {login or 'no one named'}, not the App or a maintainer"
    return None


def login_of(user: object) -> str:
    return str(user.get("login") or "") if isinstance(user, dict) else ""


def trusted(tools: Tools, env: Mapping[str, str], repo: str, login: str) -> bool:
    """The App, or an account whose role on `repo` is admin or maintain."""
    if login == APP_LOGIN:
        return True
    if not login or login.endswith("[bot]"):
        return False
    name = urllib.parse.quote(login, safe="")
    resp = get(tools, env, f"/repos/{repo}/collaborators/{name}/permission")
    doc = resp.json() if resp.status == OK else None
    return isinstance(doc, dict) and doc.get("role_name") in TRUSTED_ROLES


def refused(tools: Tools, env: Mapping[str, str], root: Path, tag: str) -> bool:
    """check's refusals, one `::error::` each; whether there was any."""
    version = version_of(tag)
    repo = env.get("GITHUB_REPOSITORY", "")

    def read(path: str) -> str | None:
        found = root / path
        return found.read_text(encoding="utf-8") if found.is_file() else None

    why = [f"{tag}'s tree: {w}" for w in tree_refusals(read, version)]
    if (maker := untrusted(tools, env, repo, tag)) is not None:
        why.append(maker)
    for one in why:
        print(f"::error::{INPUT} {tag} refused: {one}", flush=True)
    return bool(why)


def newest(tools: Tools, env: Mapping[str, str], repo: str, version: str) -> bool:
    """Is `version` the repo's newest release tag? Only then does it take `latest`."""
    mine = tuple(int(p) for p in version.split("."))
    for page in range(1, TAG_PAGES + 1):
        resp = get(tools, env, f"/repos/{repo}/tags?per_page={PER_PAGE}&page={page}")
        tags = resp.json() if resp.status == OK else None
        if not isinstance(tags, list):
            cannot(f"the tags of {repo} cannot be listed: {resp.status}")
        for one in tags:
            name = str(one.get("name") or "") if isinstance(one, dict) else ""
            m = SEMVER.fullmatch(name.removeprefix("v")) if name.startswith("v") else None
            if m and tuple(int(p) for p in m.groups()) > mine:
                print(f"latest stays: {name} is a newer release than {version}", flush=True)
                return False
        if len(tags) < PER_PAGE:
            return True
    cannot(f"{repo} has more than {TAG_PAGES * PER_PAGE} tags to compare {version} with")
    return False
