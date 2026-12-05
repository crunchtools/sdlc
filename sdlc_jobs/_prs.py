"""What a pull request's run says about a commit: its tree, the PR a push merged, its jobs.

`check` skips the gates on a default-branch push, or a release dispatch, whose tree
is the tree its merged pull request's newest `check` passed on, as that check's log
records it (`tested_by`), and on the App's release pull
request when its tree is the release of such a commit (`release_of`). The release
build stamps the tree it built from.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections.abc import Mapping
from functools import partial

from sdlc_jobs import _bump
from sdlc_jobs._core import Tools, api, call, cannot

TREE_LABEL = "com.crunchtools.build.tree"
WORKFLOW = ".github/workflows/ci.yml"
CHECK_JOB = "sdlc / check (pull_request)"
TREE = re.compile(r"[0-9a-f]{40}")
# The line `check` prints on a pull request naming the tree it tested (`tested_line`).
TESTED_TAG = "sdlc-tested:"
TESTED = re.compile(r"(?<=Z )sdlc-tested: tree=[0-9a-f]{40} pr=[0-9]+ base=\S+$")
# A token that may not list Actions runs: local-release.sh's App token on a private
# repo, where the Ashigaru App holds no Actions permission (a1654). CI's token can.
# Or may not list a commit's pull requests: a private repo whose ci.yml predates the
# template's `pull-requests: read` on `check` (a2174).
FORBIDDEN = 403
NOT_FOUND = 404
GONE = 410
OK = 200
# What GitHub says when a token lacks the permission; a rate limit's 403 says otherwise.
NOT_PERMITTED = b"Resource not accessible by integration"
# The mode `_release.release_commit` writes every edited file with, and the modes of
# a file whose text `release_edits` may read (a symlink's or a submodule's it may not).
BLOB_MODE = "100644"
FILE_MODES = (BLOB_MODE, "100755")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def tree_of(tools: Tools, env: Mapping[str, str], repo: str, sha: str) -> str:
    """The tree of a commit of this repo, read from the API."""
    doc = api(tools, env, "GET", f"/repos/{repo}/git/commits/{sha}")
    tree = (doc.get("tree") or {}).get("sha") if isinstance(doc, dict) else None
    if not (isinstance(tree, str) and TREE.fullmatch(tree)):
        cannot(f"commit {sha} of {repo} has no readable tree")
    return tree


def pulls_of(tools: Tools, env: Mapping[str, str], repo: str, sha: str) -> object:
    """The pull requests that hold `sha`; [] when the token may not list them.

    A 403 for want of the permission is no evidence of any pull request: no release,
    and every gate runs. Any other answer but 200, a rate limit's 403 among them, is
    still a 2: retried, not a release silently skipped.
    """
    q = f"/repos/{repo}/commits/{sha}/pulls"
    resp = call(tools, env, "GET", q)
    if resp.status == FORBIDDEN and NOT_PERMITTED in resp.body:
        print(f"gates: this token may not read {repo}'s pull requests (403); no PR evidence")
        return []
    if resp.status != OK:
        cannot(f"GET {q} answered {resp.status}: {resp.body[:300]!r}")
    return resp.json()


def merged_pull(tools: Tools, env: Mapping[str, str], repo: str, sha: str) -> dict | None:
    """The one pull request that merged `sha`; None for a direct push or more than one."""
    prs = pulls_of(tools, env, repo, sha)
    merged = [p for p in prs if p.get("merged_at")] if isinstance(prs, list) else []
    if len(merged) != 1:
        return None
    head = str((merged[0].get("head") or {}).get("sha", ""))
    return merged[0] if TREE.fullmatch(head) else None


def pr_runs(tools: Tools, env: Mapping[str, str], repo: str, head: str) -> object:
    """The ci.yml runs listed for `head`'s pull request events; {} when the token may not.

    A 403 is no evidence the pull request passed, so the push runs every gate itself.
    Any other answer but 200, a 401 or a 404 among them, is still a 2.
    """
    q = f"/repos/{repo}/actions/runs?head_sha={head}&event=pull_request&per_page=50"
    resp = call(tools, env, "GET", q)
    if resp.status == FORBIDDEN:
        print(f"gates: this token may not read {repo}'s Actions runs (403); no PR evidence")
        return {}
    if resp.status != OK:
        cannot(f"GET {q} answered {resp.status}: {resp.body[:300]!r}")
    return resp.json()


def newest_job(
    tools: Tools, env: Mapping[str, str], repo: str, head: str, name: str
) -> dict | None:
    """Job `name` of the newest run of this repo's ci.yml on `head`, as GitHub ran it.

    The newest run, whatever it concluded: an older success behind a newer failure
    or cancellation is no evidence. The jobs listed are the run's latest attempt.
    None when there is no such run or job, or the token may not list the runs.
    """
    doc = pr_runs(tools, env, repo, head)
    runs = [
        r
        for r in (doc.get("workflow_runs") or [] if isinstance(doc, dict) else [])
        if r.get("path") == WORKFLOW and (r.get("head_repository") or {}).get("full_name") == repo
    ]
    if not runs:
        return None
    newest = max(runs, key=lambda r: int(r.get("id") or 0))
    jobs = api(tools, env, "GET", f"/repos/{repo}/actions/runs/{newest.get('id')}/jobs")
    found = [
        j
        for j in (jobs.get("jobs") or [] if isinstance(jobs, dict) else [])
        if j.get("name") == name
    ]
    return found[0] if len(found) == 1 else None


def tested_line(tree: str, number: object, base: str) -> str:
    """What `check` prints on a pull request: the tree it checked out, the PR and its base."""
    return f"{TESTED_TAG} tree={tree} pr={number} base={base}"


def tested_by(tools: Tools, env: Mapping[str, str], repo: str, job: Mapping) -> str | None:
    """The one `tested_line` in `job`'s log; None when it has none, or more than one.

    Repo code the gates run could print a second line, which only makes its own
    evidence void. A log GitHub no longer keeps, or may not show, is no evidence.
    """
    q = f"/repos/{repo}/actions/jobs/{job.get('id')}/logs"
    resp = call(tools, env, "GET", q)
    if resp.status in (FORBIDDEN, NOT_FOUND, GONE):
        print(f"gates: {q} answered {resp.status}; no record of the tree it tested")
        return None
    if resp.status != OK:
        cannot(f"GET {q} answered {resp.status}: {resp.body[:300]!r}")
    lines = resp.body.decode(errors="replace").splitlines()
    # Each line of a job log starts with its timestamp.
    found = [m.group(0) for m in map(TESTED.search, lines) if m]
    return found[0] if len(found) == 1 else None


def blob_sha(text: str) -> str:
    """The git blob id of `text` as the git data API stores it, UTF-8."""
    utf8 = text.encode()
    return hashlib.sha1(b"blob %d\0" % len(utf8) + utf8, usedforsecurity=False).hexdigest()


def listing(tools: Tools, env: Mapping[str, str], repo: str, tree: str) -> dict | None:
    """Every file of `tree` as path -> (mode, blob); None when GitHub truncated the listing.

    Directories are left out: a tree is its files, so two listings are equal exactly
    when the trees are.
    """
    doc = api(tools, env, "GET", f"/repos/{repo}/git/trees/{tree}?recursive=1")
    if not isinstance(doc, dict) or doc.get("truncated"):
        return None
    return {
        str(e.get("path")): (str(e.get("mode")), str(e.get("sha")))
        for e in doc.get("tree") or []
        if isinstance(e, dict) and e.get("type") != "tree"
    }


def sole_parent(
    tools: Tools, env: Mapping[str, str], repo: str, head: str
) -> tuple[str | None, str]:
    """`head`'s one parent, None for a root or a merge, and the UTC day it was committed."""
    doc = api(tools, env, "GET", f"/repos/{repo}/git/commits/{head}")
    if not isinstance(doc, dict):
        cannot(f"commit {head} of {repo} is not a readable commit")
    day = str((doc.get("committer") or {}).get("date") or "")[:10]
    if not DATE.fullmatch(day):
        cannot(f"commit {head} of {repo} has no readable committer date")
    parents = doc.get("parents")
    if not (isinstance(parents, list) and len(parents) == 1 and isinstance(parents[0], dict)):
        return None, day
    parent = str(parents[0].get("sha", ""))
    return (parent if TREE.fullmatch(parent) else None), day


def blob_text(
    tools: Tools, env: Mapping[str, str], repo: str, files: Mapping, path: str
) -> str | None:
    """`path`'s text among `files` (a `listing`), or None when it is not a file there."""
    mode, blob = files.get(path, ("", ""))
    if mode not in FILE_MODES:
        return None
    held = api(tools, env, "GET", f"/repos/{repo}/git/blobs/{blob}")
    if not isinstance(held, dict) or held.get("encoding") != "base64":
        raise _bump.ReleaseError(f"{path} is not a blob the API returns whole")
    try:
        return base64.b64decode(str(held.get("content", ""))).decode()
    except (binascii.Error, UnicodeDecodeError) as err:
        raise _bump.ReleaseError(f"{path} is not UTF-8 text: {err}") from err


def release_of(
    tools: Tools, env: Mapping[str, str], repo: str, head: str, version: str
) -> str | None:
    """The parent `head` releases `version` of, exactly; None when it is anything else.

    `_release.release_commit` makes the App's release commit as one commit on the
    default branch's head, whose tree is that head's with `_bump.release_edits`
    written over it. So the same edits are worked out here from the parent's files,
    dated by the commit's own UTC day as the App dated its CHANGELOG heading, and
    the tree they make must be `head`'s, file for file: tree equality, never a
    judgment of what changed. A hand-made release branch, a second commit, a
    truncated listing or a refused release is None, and the caller gates.
    """
    parent, day = sole_parent(tools, env, repo, head)
    if parent is None:
        print(f"gates: {head} is not one commit on one parent: gating")
        return None
    base = listing(tools, env, repo, tree_of(tools, env, repo, parent))
    got = listing(tools, env, repo, tree_of(tools, env, repo, head))
    if base is None or got is None:
        print(f"gates: GitHub truncated a tree of {repo}; it cannot be compared: gating")
        return None
    read = partial(blob_text, tools, env, repo, base)
    try:
        edits = _bump.release_edits(read, version, day, base)
    except _bump.ReleaseError as err:
        print(f"gates: {parent} has no release of {version} ({err}): gating")
        return None
    want = {**base, **{p: (BLOB_MODE, blob_sha(t)) for p, t in edits.items() if t is not None}}
    for gone in (p for p, t in edits.items() if t is None):
        want.pop(gone, None)
    if not edits or want != got:
        print(f"gates: {head} is not exactly the release of {version} on {parent}: gating")
        return None
    return parent
